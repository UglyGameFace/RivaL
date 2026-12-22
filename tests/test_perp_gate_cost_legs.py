"""Owner-approved perp gate change (2026-12-21): the long proof's
ABSOLUTE-profit legs grade at the realistic conservative cost
(14 bps/trade); the RELATIVE legs (challenger vs incumbent) keep the
severe 80 bps stress. Nothing else in the gate changes.

Scenarios drive the REAL gate (MultiExchangeResearch.report +
promotion.evaluate_promotion) on synthetic rows with known ground
truth:

A. REALISTIC EDGE -- challenger gross +32 bps/window, trades every
   window: profitable after 14 bps, deeply negative after 80 bps.
   The old gate held it on the severe absolute legs; the new gate
   must qualify and promote it.
B. FREQUENCY TRAP -- challenger trades 4x as often as the incumbent.
   Every conservative leg (absolute AND relative) passes, but the
   severe relative legs fail, so the gate must still hold it: proof
   the relative legs did not move off 80 bps. Its held record must
   also persist every sub-leg value (proof_detail) and name them in
   the reason.
D. XRP-60m PROFILE -- the strongest live candidate's measured shape
   (gross ~-3 bps per traded window, ~64% trade rate, conservative
   net ~-10.8 bps): the severe relative legs pass, the conservative
   absolute floor blocks. It must still be held under the new bar --
   zero promotions result from this change.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta

ASSET = "BTC"
VENUE = "hyperliquid"
CONTRACT = "BTC"
QUOTE = "USDC"
HORIZON = 5
NOW = datetime(2026, 12, 18, tzinfo=UTC)
FIRST_DAY = date(2026, 11, 27)  # 21 days -> 2026-12-17


def _targets(first_day: date, n_days: int, per_day: int):
    base = datetime.combine(first_day, time.min, tzinfo=UTC)
    for d in range(n_days):
        for i in range(per_day):
            yield base + timedelta(days=d, minutes=HORIZON * i)


def _seed_pair(store, rows, *, horizon=HORIZON):
    """rows: (target, outcome, p_challenger, p_reference,
    gross_challenger, gross_incumbent). Writes the perp_multi_forward /
    perp_multi_quote_shadow pair the live gate reads. The reference
    venue is hyperliquid, whose fee premium is 0, so scenario bps are
    exactly the COST_SCENARIOS bases (conservative 14, severe 80)."""
    from parlay_bot.perpetuals.multi_exchange import (
        MODEL,
        MultiExchangeResearch,
    )

    MultiExchangeResearch(store).initialize()
    with store.connect() as conn:
        for target, y, p, ref, gross_c, gross_i in rows:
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
                 exit_at.isoformat(), 104., 104.1, gross_c, gross_i),
            )


def _outcome(up: bool, correct: bool) -> int:
    return (1 if up else 0) if correct else (0 if up else 1)


def _scenario_a_rows():
    """Challenger always trades, 90% directionally right, +40/-40 bps;
    incumbent trades the same windows less skilfully (+10/-50)."""
    rows = []
    for idx, target in enumerate(_targets(FIRST_DAY, 21, 16)):
        up = idx % 2 == 0
        correct = idx % 10 != 9
        rows.append((
            target, _outcome(up, correct),
            0.85 if up else 0.15, 0.65 if up else 0.35,
            40.0 if correct else -40.0,
            10.0 if correct else -50.0,
        ))
    return rows


def _scenario_b_rows():
    """Challenger always trades (+52/-52, 90% right). Incumbent trades
    only every 4th window (reference 0.5 = cash otherwise) and matches
    the challenger's gross when it does trade."""
    rows = []
    for idx, target in enumerate(_targets(FIRST_DAY, 21, 16)):
        up = idx % 2 == 0
        correct = idx % 10 != 9
        gross_c = 52.0 if correct else -52.0
        if idx % 4 == 0:
            ref, gross_i = (0.65 if up else 0.35), gross_c
        else:
            ref, gross_i = 0.5, 0.0
        rows.append((
            target, _outcome(up, correct),
            0.85 if up else 0.15, ref, gross_c, gross_i,
        ))
    return rows


def _scenario_d_rows():
    """XRP-60m's measured profile: trades ~64% of windows, accurate
    probabilities, but gross is a small steady loss (-3 bps per traded
    window); the incumbent loses slightly more (-4.5)."""
    rows = []
    for idx, target in enumerate(_targets(FIRST_DAY, 21, 16)):
        up = idx % 2 == 0
        trades = idx % 25 < 16
        if trades:
            correct = idx % 10 != 9
            rows.append((
                target, _outcome(up, correct),
                0.85 if up else 0.15, 0.65 if up else 0.35,
                -3.0, -4.5,
            ))
        else:
            rows.append((
                target, 1 if idx % 4 < 2 else 0,
                0.5, 0.5, 0.0, 0.0,
            ))
    return rows


def test_absolute_legs_grade_at_conservative_14bps(learning_store):
    from parlay_bot.perpetuals.multi_exchange import MultiExchangeResearch
    from parlay_bot.perpetuals.promotion import evaluate_promotion

    _seed_pair(learning_store, _scenario_a_rows())
    report = MultiExchangeResearch(learning_store).report(
        asset=ASSET, horizon_minutes=HORIZON, now=NOW)
    conservative = report["after_cost"]["conservative"]
    severe = report["after_cost"]["severe"]
    # Ground truth: profitable at 14 bps, unprofitable at 80 bps.
    assert conservative["challenger_mean_net_bps"] > 0
    assert severe["challenger_mean_net_bps"] < 0
    assert report["daily_stress"]["conservative"]["challenger_lower"] > 0
    assert report["daily_stress"]["conservative"]["positive_days"] == 21
    # The severe RELATIVE legs pass (incumbent is worse still), so the
    # severe absolute legs were the only blockers under the old bar.
    assert severe["challenger_mean_net_bps"] > severe["incumbent_mean_net_bps"]
    assert report["daily_stress"]["severe"]["incremental_lower"] > 0
    assert report["cost_advantage_qualified"] is True
    assert report["shadow_candidate_qualified"] is True
    row = evaluate_promotion(
        learning_store, asset=ASSET, horizon=HORIZON, now=NOW)
    assert row["status"] == "promoted"
    assert row["engine"] == "multi"


def test_relative_legs_still_grade_at_severe_80bps(learning_store):
    from parlay_bot.perpetuals.multi_exchange import MultiExchangeResearch

    _seed_pair(learning_store, _scenario_b_rows())
    report = MultiExchangeResearch(learning_store).report(
        asset=ASSET, horizon_minutes=HORIZON, now=NOW)
    conservative = report["after_cost"]["conservative"]
    severe = report["after_cost"]["severe"]
    # Every conservative leg passes -- absolute and relative alike.
    assert conservative["challenger_mean_net_bps"] > 0
    assert conservative["challenger_mean_net_bps"] > (
        conservative["incumbent_mean_net_bps"])
    assert report["daily_stress"]["conservative"]["challenger_lower"] > 0
    assert report["daily_stress"]["conservative"]["incremental_lower"] > 0
    assert report["daily_stress"]["conservative"]["positive_days"] == 21
    # The severe relative legs fail on the trade-frequency penalty:
    # the gate must therefore still hold this candidate.
    assert severe["challenger_mean_net_bps"] < severe["incumbent_mean_net_bps"]
    assert report["daily_stress"]["severe"]["incremental_lower"] < 0
    assert report["cost_advantage_qualified"] is False
    assert report["shadow_candidate_qualified"] is False


def test_held_record_persists_every_sub_leg_value(learning_store):
    from parlay_bot.perpetuals.promotion import evaluate_promotion

    _seed_pair(learning_store, _scenario_b_rows())
    row = evaluate_promotion(
        learning_store, asset=ASSET, horizon=HORIZON, now=NOW)
    assert row["status"] == "held"
    # The reason names the long-proof sub-leg values that failed.
    assert "long_proof:" in row["reason"]
    assert "conservative challenger_net=" in row["reason"]
    assert "severe challenger_net=" in row["reason"]
    assert "incremental_lower=" in row["reason"]
    # And the persisted record carries every sub-leg value, readable
    # back from the table itself (the N1 margins lesson).
    with learning_store.connect() as conn:
        saved = conn.execute(
            """SELECT proof_detail FROM perp_model_promotion
               WHERE asset=? AND horizon_minutes=?""",
            (ASSET, HORIZON),
        ).fetchone()
    assert saved is not None and saved["proof_detail"]
    detail = json.loads(saved["proof_detail"])
    for scenario in ("conservative", "severe"):
        after_cost = detail["after_cost"][scenario]
        assert after_cost["challenger_mean_net_bps"] is not None
        assert after_cost["incumbent_mean_net_bps"] is not None
        daily = detail["daily_stress"][scenario]
        assert daily["days"] == 21
        assert daily["challenger_lower"] is not None
        assert daily["incremental_lower"] is not None
        assert daily["positive_days"] is not None
    assert detail["after_cost"]["conservative"][
        "challenger_mean_net_bps"] > 0
    assert detail["after_cost"]["severe"][
        "challenger_mean_net_bps"] < 0
    assert detail["cost_advantage_qualified"] is False
    assert detail["shadow_candidate_qualified"] is False
    assert detail["quote_pairs"] == 336
    assert detail["calibration_status"] == "research_screen_passed"


def test_xrp_profile_still_held_under_new_bar(learning_store):
    from parlay_bot.perpetuals.multi_exchange import MultiExchangeResearch
    from parlay_bot.perpetuals.promotion import evaluate_promotion

    _seed_pair(learning_store, _scenario_d_rows())
    report = MultiExchangeResearch(learning_store).report(
        asset=ASSET, horizon_minutes=HORIZON, now=NOW)
    conservative = report["after_cost"]["conservative"]
    severe = report["after_cost"]["severe"]
    # The measured XRP-60m shape: conservative net ~-10.8 bps.
    assert -13.0 < conservative["challenger_mean_net_bps"] < 0
    # Severe relative legs pass -- the challenger loses less.
    assert severe["challenger_mean_net_bps"] > severe["incumbent_mean_net_bps"]
    assert report["daily_stress"]["severe"]["incremental_lower"] > 0
    # The conservative absolute floor is what blocks it. No promotion.
    assert report["cost_advantage_qualified"] is False
    assert report["shadow_candidate_qualified"] is False
    row = evaluate_promotion(
        learning_store, asset=ASSET, horizon=HORIZON, now=NOW)
    assert row["status"] != "promoted"
    assert row["engine"] == "live"
