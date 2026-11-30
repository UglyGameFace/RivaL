"""Menu untangle Phase 3: the model card answers the four questions.

One card per model — Graded (metric · baseline · window · scope),
Winning?, Learning?, Edge real? — with the gate legs read from the best
scope's own saved evaluation, and venues that are graded but never
promotion-evaluated shown with their real record and a plain
NOT EVALUATED verdict — dYdX with its stronger RESEARCH ONLY verdict.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app.model_detail import model_embed, model_report
from parlay_bot.perpetuals.family_governance import FAMILY_PROMOTION_SCHEMA
from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime.now(UTC).replace(microsecond=0)
FAMILY = "pooled_5m_aaaaaaaaaaaa"


@pytest.fixture
def store(tmp_path):
    hot = SQLiteHotStore(tmp_path / "phase3.sqlite")
    market = PerpetualMarketStore(hot)
    market.initialize()
    ForwardAccuracyMonitor(market).initialize()
    ShadowModelCompetition(hot).initialize()
    with hot.connect() as conn:
        conn.executescript(FAMILY_PROMOTION_SCHEMA)
    yield hot
    hot.close()


def _evidence(**overrides):
    evidence = {
        "targets": 400, "days": 25, "forward_gain": .004,
        "eligible_quotes": 380, "closed_quotes": 360, "challenger_trades": 200,
        "invalid_rows": 0, "missing_quote_windows": 20, "duplicate_target_rows": 0,
        "quote_coverage": 360 / 380, "calibration_status": "research_screen_passed",
        "qualified": True, "input_complete": True,
        "cost_proof": {
            "severe": {"qualified": True, "paired_gain_bps": 3.0, "windows": 300,
                       "candidate_net_lower_bps": 1.0, "paired_lower_bps": 0.5},
            "conservative": {"qualified": True, "paired_gain_bps": 4.0, "windows": 300,
                             "candidate_net_lower_bps": 2.0, "paired_lower_bps": 1.0}},
    }
    evidence.update(overrides)
    return evidence


def _promotion(store, venue, horizon, evidence, *, status="held", selected=None):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_family_promotion (venue,contract,quote,asset,horizon_minutes,
                 evaluated_at,selected_family,status,reason,evidence_json)
               VALUES (?,?,?,?,?,?,?,?, 'test',?)""",
            (venue, f"BTC-{venue}", "USDT", "BTC", horizon, NOW.isoformat(),
             selected, status, json.dumps(evidence)))


_SEQ = iter(range(10**6))


def _call(store, *, family, venue, p, main, up, horizon=5):
    i = next(_SEQ)
    issued = NOW - timedelta(hours=1)
    ref = (issued - timedelta(seconds=i)).isoformat()
    y = int(up)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
                 horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
                 probability_up,incumbent_up,baseline_up,training_count,training_sha256,
                 settled_at,outcome_up,model_brier,incumbent_brier,baseline_brier)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (venue, f"BTC-{venue}", "USDT", "BTC", horizon, family, ref,
             issued.isoformat(), issued.isoformat(), p, main, .5, 10, "t" * 64,
             issued.isoformat(), y, (p - y) ** 2, (main - y) ** 2, .25))


def _fields(embed):
    return {f.name: f.value for f in embed.fields}


def test_card_answers_all_four_questions_in_order(store):
    _promotion(store, "okx", 5, {FAMILY: _evidence()})
    embed = model_embed(model_report(store, "BTC", "6-year"), asset="BTC", name="6-year")
    names = [f.name for f in embed.fields]
    graded = next(i for i, n in enumerate(names) if n.startswith("🎯 Graded"))
    winning = next(i for i, n in enumerate(names) if n.startswith("🏆 Winning?"))
    learning = next(i for i, n in enumerate(names) if n.startswith("🧠 Learning?"))
    edge = next(i for i, n in enumerate(names) if n.startswith("🏁 Edge real?"))
    assert graded < winning < learning < edge
    fields = _fields(embed)
    assert "paired Brier" in fields[names[graded]]
    assert "last 30 days" in fields[names[graded]]
    assert "OKX Swaps · BTC · USDT · 5-minute" in fields[names[graded]]
    # Learning: the 6-year model is a frozen offline artifact, and its
    # improvement is not measured — the card says both, plainly.
    assert "Frozen offline model" in fields[names[learning]]
    assert "Not measured" in fields[names[learning]]
    # After-cost is a permanent field now, not a button's note.
    costs = fields["💸 After costs (best scope)"]
    assert "paired +3.0 bps per trade over 300 windows" in costs
    assert "real fills are NOT verified" in costs


def test_card_verdict_is_the_registrys_selection(store):
    _promotion(store, "okx", 5, {FAMILY: _evidence()},
               status="promoted_paper", selected=FAMILY)
    embed = model_embed(model_report(store, "BTC", "6-year"), asset="BTC", name="6-year")
    legs = _fields(embed)["🏁 Edge real? — qualification checks (best scope)"]
    assert "**QUALIFIED (paper)**" in legs


def test_dydx_record_shows_with_a_research_only_verdict(store):
    """dYdX grades the pooled family's calls but is scoped research
    only (no executable-quote source): the card must show the graded
    record and say RESEARCH ONLY — never promotable, with the reason —
    never omit the venue, never dress it as a fail."""
    _promotion(store, "okx", 5, {FAMILY: _evidence()})
    for k in range(30):
        _call(store, family=FAMILY, venue="dydx", p=.6, main=.55, up=k < 18)
    report = model_report(store, "BTC", "6-year")
    unevaluated = report["horizons"][5]["unevaluated"]
    assert [u["venue"] for u in unevaluated] == ["dydx"]
    assert unevaluated[0]["n"] == 30 and unevaluated[0]["right"] == 18
    embed = model_embed(report, asset="BTC", name="6-year")
    block = _fields(embed)["🛰️ Graded but never promotion-evaluated"]
    assert "30 graded calls" in block
    assert "no executable-quote source for dYdX" in block
    assert "RESEARCH ONLY — never promotable" in block
    # And the gate legs stay about the evaluated scope only.
    legs = _fields(embed)["🏁 Edge real? — qualification checks (best scope)"]
    assert "OKX Swaps · BTC · USDT · 5-minute" in legs


def test_no_unevaluated_block_when_every_venue_is_evaluated(store):
    _promotion(store, "okx", 5, {FAMILY: _evidence()})
    for k in range(5):
        _call(store, family=FAMILY, venue="okx", p=.6, main=.55, up=True)
    embed = model_embed(model_report(store, "BTC", "6-year"), asset="BTC", name="6-year")
    assert "🛰️ Graded but never promotion-evaluated" not in _fields(embed)
