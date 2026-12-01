"""Detailed Research: pick any model on trial and see its own page.

The page reads only records RivaL already keeps (the hourly promotion
check, early stop, the test-model ledger and market conditions), compares
each test call with the main model's call on the same candle, and never
judges from fewer than 20 calls.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import discord
import pytest

from parlay_bot.discord_app import model_detail
from parlay_bot.discord_app.model_detail import model_embed, model_report, trial_models
from parlay_bot.discord_app.research_dashboard import ResearchDashboard
from parlay_bot.perpetuals.early_stop import EarlyStop
from parlay_bot.perpetuals.family_governance import FAMILY_PROMOTION_SCHEMA
from parlay_bot.perpetuals.forward_audit import MODEL, ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
from parlay_bot.storage.hot import SQLiteHotStore

NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def store(tmp_path):
    hot = SQLiteHotStore(tmp_path / "detail.sqlite")
    market = PerpetualMarketStore(hot)
    market.initialize()
    ForwardAccuracyMonitor(market).initialize()
    ShadowModelCompetition(hot).initialize()
    EarlyStop(hot).initialize()
    with hot.connect() as conn:
        conn.executescript(FAMILY_PROMOTION_SCHEMA)
    yield hot
    hot.close()


def _promotion(store, venue, horizon, evidence, asset="BTC"):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_family_promotion (venue,contract,quote,asset,horizon_minutes,
                 evaluated_at,selected_family,status,reason,evidence_json)
               VALUES (?,?,?,?,?,?,NULL,'held','test',?)""",
            (venue, f"{asset}-{venue}", "USDT", asset, horizon, NOW.isoformat(),
             json.dumps(evidence)))


_SEQ = iter(range(10**6))


def _call(store, *, family, p, main, up, horizon=5, venue="okx", regime=None):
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
            (venue, f"BTC-{venue}", "USDT", "BTC", horizon, family, ref, issued.isoformat(),
             issued.isoformat(), p, main, .5, 10, "t" * 64, issued.isoformat(), y,
             (p - y) ** 2, (main - y) ** 2, .25))
        if regime:
            conn.execute(
                """INSERT INTO perp_forward_regimes (venue,contract,quote,horizon_minutes,
                     model_version,reference_opened_at,issued_at,method_version,regime,
                     five_min_volatility_pct,feature_sha256,weights_sha256)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (venue, f"BTC-{venue}", "USDT", horizon, MODEL, ref, issued.isoformat(),
                 "v1", regime, .1, "f" * 64, "w" * 64))


def _info(days, targets, gain, **extra):
    return {"days": days, "targets": targets, "forward_gain": gain, **extra}


def _seed(store):
    _promotion(store, "okx", 5, {
        "regime_v1": _info(12, 300, .004,
            eligible_quotes=280, closed_quotes=260, challenger_trades=120,
            invalid_rows=0, missing_quote_windows=20, duplicate_target_rows=0,
            quote_coverage=260 / 280, calibration_status="research_screen_passed",
            qualified=False, input_complete=True,
            cost_proof={
                "severe": {"qualified": False, "paired_gain_bps": -.5, "windows": 200,
                           "candidate_net_lower_bps": -1.0, "paired_lower_bps": -0.8},
                "conservative": {"qualified": True, "paired_gain_bps": 1.2, "windows": 200,
                                 "candidate_net_lower_bps": 0.5, "paired_lower_bps": 0.4}}),
        "pooled_5m_aaaaaaaaaaaa": _info(3, 40, .01),
        "pooled_5m_bbbbbbbbbbbb": _info(12, 649, -.002),
        "cross_all_v1": _info(11, 581, -.06),
    })
    _promotion(store, "bybit", 5, {"regime_v1": _info(12, 100, -.002)})
    _promotion(store, "okx", 15, {"regime_v1": _info(9, 120, .001),
                                  "pooled_15m_cccccccccccc": _info(9, 200, .0)})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_family_early_stop (venue,contract,quote,horizon_minutes,family,
                 stopped_at,rule_version,targets,days,model_brier,incumbent_brier,loss,
                 loss_lower) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("okx", "BTC-okx", "USDT", 5, "cross_all_v1", NOW.isoformat(), "t", 581, 11, .34,
             .26, .06, .05))
    # 40 trend-only calls at 58%: 30 right; the main model was right on 20.
    for k in range(40):
        main = .58 if k < 20 else (.42 if k < 30 else .58)   # wrong on k = 20..39
        _call(store, family="regime_v1", p=.58, main=main, up=k < 30,
              regime="quiet" if k < 30 else "turbulent")


def test_the_picker_lists_every_model_on_trial_for_the_coin(store):
    _seed(store)
    _promotion(store, "okx", 5, {"cross_v1": _info(1, 5, .0)}, asset="ETH")
    # One entry per model (6-year versions fold), longest-running first.
    assert trial_models(store, "BTC") == ["6-year", "Trend-only", "Cross-all"]
    assert trial_models(store, "ETH") == ["Cross-exch"]


def test_saved_lab_designs_keep_identity_and_old_watch_links_after_renaming(store, monkeypatch):
    from parlay_bot.discord_app.model_watch import compare_embed
    from parlay_bot.perpetuals import model_lab

    monkeypatch.setattr(model_lab, "_GENOMES", {})
    designs = [dict(model_lab.SEEDS[0]), {**model_lab.SEEDS[0], "l2": .01}]
    families = [model_lab.family_of(g, 5) for g in designs]
    with store.connect() as conn:
        conn.execute(model_lab.GENOME_SCHEMA)
        for family, genome in zip(families, designs):
            conn.execute("INSERT INTO rival_lab_genomes "
                "(family,horizon_minutes,genome_json,status,opened_at) VALUES (?,?,?,?,?)",
                (family, 5, json.dumps(model_lab.canonical(genome, 5)), "active", NOW.isoformat()))
    _promotion(store, "okx", 5, {families[0]: _info(2, 101, .003),
                                  families[1]: _info(1, 55, -.002)})
    assert set(trial_models(store, "BTC")) == set(families)
    reports = {f: model_report(store, "BTC", f) for f in families}
    assert [reports[f]["horizons"][5]["results"] for f in families] == [101, 55]
    old = model_report(store, "BTC", "Lab " + families[0].rsplit("_", 1)[-1][:6])
    assert old["horizons"][5]["family"] == families[0]
    embed = model_embed(old, asset="BTC", name="Lab d91792")
    assert "Price+vol+volume+RSI/MACD" in embed.title and "momentum" in embed.description
    assert "regularization" in embed.description and "lab_" not in str(embed.to_dict())
    compared = str(compare_embed(reports, asset="BTC").to_dict())
    assert "Price+vol+volume+RSI/MACD" in compared and "lab_" not in compared


def test_the_report_compares_like_with_like(store):
    _seed(store)
    report = model_report(store, "BTC", "Trend-only")
    five = report["horizons"][5]
    assert five["family"] == "regime_v1"
    assert (five["days"], five["results"]) == (12, 300)
    assert five["gain"] == pytest.approx((300 * .004 - 100 * .002) / 400)
    assert (five["ahead"], len(five["exchanges"])) == (1, 2)
    assert five["fees"] == {"severe": -.5, "conservative": 1.2}
    led = five["ledger"]
    assert (led["n"], led["right"], led["main_right"]) == (40, 30, 20)
    assert five["bands"][1]["n"] == 40               # every call was 58%
    assert five["conditions"]["quiet"]["n"] == 30
    assert set(report["horizons"]) == {5, 15}         # no 60-min trial
    # The most advanced 6-year version per timeframe, not the newest one.
    assert model_report(store, "BTC", "6-year")["horizons"][5]["family"] == (
        "pooled_5m_bbbbbbbbbbbb")
    assert model_report(store, "BTC", "Cross-all")["horizons"][5]["cut"] == 1
    assert model_report(store, "BTC", "Nope") is None


def test_the_page_answers_how_it_works_how_accurate_and_whats_left(store):
    _seed(store)
    embed = model_embed(model_report(store, "BTC", "Trend-only"), asset="BTC",
                        name="Trend-only")
    fields = {f.name: f.value for f in embed.fields}
    assert embed.title == "🧪 Trend-only · BTC · model detail"
    assert "only speaks when the market is trending" in embed.description
    assert "🟢 **Ahead so far**, not proven." in embed.description
    assert "5-minute: day 12/21 · 300/150 results (best single exchange) · ahead of the baseline model on 1 of 2" \
        in embed.description
    timeframes = fields["🏆 Winning? — accuracy by timeframe"].split("```")[1].strip().splitlines()
    assert timeframes[1].split() == ["5m", "75.0%", "50.0%", "+2.5", "300", "12/21"]
    assert timeframes[3].split()[:2] == ["60m", "—"]
    exchanges = fields["🏦 By exchange (5-minute)"].split("```")[1].strip().splitlines()
    # Phase 4: the table carries the canonical venue name (the
    # 12-char column truncates it, a width constraint, not a rename).
    assert exchanges[1].split() == ["OKX", "Swaps", "300", "+4.0", "ahead"]
    assert exchanges[2].split() == ["Bybit", "100", "-2.0", "behind"]
    # 58% calls came true 75% of the time over 40 calls: beyond noise (±13.7%).
    assert fields["🎚️ Is its confidence honest?"].startswith(
        "**Underconfident:** says 58% on average, right 75%.")
    calm = fields["🌦️ Calm vs wild markets"].split("```")[1].strip().splitlines()
    assert calm[1].split()[0] == "Quiet" and calm[2].split()[:2] == ["Turbulent", "few"]
    # Phase 3: the proxy checklist is gone. The "Edge real?" field shows
    # the best scope's OWN saved gate legs (okx · BTC · USDT · 5-min):
    # outcomes fail on days (12 < 21), cost fails on the severe proof;
    # baselines, quotes and records pass on this scope's numbers.
    legs = fields["🏁 Edge real? — qualification checks (best scope)"]
    assert "⬜ Outcomes: 300/150 independent targets · day 12 (21 required)" in legs
    assert "✅ Baselines: paired error gain +4.0 vs the baseline model · calibration passed" in legs
    assert "✅ Quotes: 280/150 eligible · 260/150 with matched exits" in legs
    assert "⬜ Cost:" in legs
    assert "✅ Records: 0 invalid rows (needs 0)" in legs
    assert "**NOT QUALIFIED** — first failing leg: outcomes" in legs
    assert "best scope okx · BTC · USDT" in embed.description
    graded = fields["🎯 Graded — how it's scored"]
    assert "**Best scope:** OKX Swaps · BTC · USDT · 5-minute" in graded
    costs = fields["💸 After costs (best scope)"]
    assert "paired -0.5 bps per trade over 200 windows" in costs
    assert "paired +1.2 bps per trade over 200 windows" in costs
    assert "not qualified in this scope" in costs
    assert all(len(v) < 1024 for v in fields.values()) and len(embed) < 6000
    assert "takes over only after the registry qualifies it in a scope" in embed.footer.text


def test_a_cut_model_says_so_and_an_unknown_one_explains(store):
    _seed(store)
    liq = model_embed(model_report(store, "BTC", "Cross-all"), asset="BTC", name="Cross-all")
    assert "🛑 **Cut for losing** on every exchange it ran on." in liq.description
    missing = model_embed(None, asset="BTC", name="Old model")
    assert "no recent trial results" in missing.description


def test_every_listed_model_has_a_plain_description():
    from parlay_bot.discord_app.trial_board import _NAMES

    for name in {*_NAMES.values(), "6-year", "Boosted", "History"}:
        assert name in model_detail.HOW_IT_WORKS, name


class _Edit:
    def __init__(self):
        self.response = SimpleNamespace(defer=self._noop)
        self.shown = None
        self.view = None

    async def _noop(self, *a, **k):
        return None

    async def edit_original_response(self, *, embed, view):
        self.shown, self.view = embed, view


@pytest.mark.asyncio
async def test_detailed_research_opens_a_models_page_and_back(store):
    _seed(store)
    view = ResearchDashboard(owner_id=1, market=SimpleNamespace(store=store),
                             venues=("okx",))
    view.screen, view.section = "accuracy", "better"
    view._rebuild()
    view._render_full = lambda: _plain()  # the card itself is tested elsewhere
    await view.render()
    picker = next(i for i in view.children if getattr(i, "custom_id", "") ==
                  "rival:research:model")
    assert [o.label for o in picker.options] == ["6-year", "Trend-only", "Cross-all"]
    assert picker.row == 4 and len({i.row for i in view.children}) <= 5
    # The exchange picker gave its row to the model picker on this card.
    assert not any(getattr(i, "custom_id", "") == "rival:research:venue"
                   for i in view.children)

    interaction = _Edit()
    picker._values = ["Trend-only"]
    await picker.callback(interaction)
    assert interaction.shown.title == "🧪 Trend-only · BTC · model detail"
    ids = {getattr(i, "custom_id", "") for i in interaction.view.children}
    assert {"rival:research:model:back", "rival:research:model"} <= ids
    back = next(i for i in interaction.view.children
                if getattr(i, "custom_id", "") == "rival:research:model:back")
    await back.callback(interaction)
    assert view.model is None and interaction.shown.title == "Results"


async def _plain():
    return discord.Embed(title="Results")


def test_a_retired_model_is_not_offered(store):
    """liq_v1 was retired Nov 11 (switch off): its old rows stay, the picker hides it."""
    _seed(store)
    _promotion(store, "gate", 5, {"liq_v1": _info(11, 581, -.06)})
    assert "Liquidity" not in trial_models(store, "BTC")


def test_a_failed_ledger_read_says_unknown_not_no_calls(store, monkeypatch):
    """Nov 11: each read has its own connection, and a failed one is shown
    as "?" (couldn't read), never as "few calls" or a zero."""
    _seed(store)
    real = model_detail._ledger

    def flaky(store_, **kw):
        return None if kw["horizon"] == 5 else real(store_, **kw)

    monkeypatch.setattr(model_detail, "_ledger", flaky)
    report = model_report(store, "BTC", "Trend-only")
    assert report["horizons"][5]["ledger_ok"] is False
    assert report["horizons"][15]["ledger_ok"] is True    # the other timeframe still reads
    assert report["horizons"][5]["results"] == 300         # promotion evidence unaffected
    text = model_detail._timeframes(report)
    five = next(line for line in text.splitlines() if line.startswith("  5m"))
    assert five.split()[1:3] == ["?", "?"]
    assert "couldn't read right now" in text

    from parlay_bot.discord_app.model_watch import compare_embed
    table = compare_embed({"Trend-only": report}, asset="BTC").fields[0].value
    assert " ? " in table and "few" not in table.split("Trend-only", 1)[1].split("\n")[0]


def test_the_page_explains_why_a_model_is_ahead_or_behind(store):
    """Nov 11: every model page says where its edge (or loss) comes from,
    from its own graded calls only."""
    _seed(store)
    report = model_report(store, "BTC", "Trend-only")
    text = model_detail.why(report)
    # 40 calls at 58%: 30 came true (quiet), 10 did not (turbulent); the main
    # model was right on 20 of them.
    assert text.startswith("On its 5-minute calls it is **ahead of** the baseline model")
    assert "Most of that comes from **calm markets**" in text
    assert "a lead to watch, not proof" in text
    fields = {f.name: f.value for f in model_embed(report, asset="BTC",
                                                   name="Trend-only").fields}
    assert fields["💡 Why it's ahead or behind"] == text


def _passing_evidence(**overrides):
    """A complete saved evaluation whose every gate leg passes."""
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


def _gate_report(gate):
    return {"asset": "BTC", "name": "6-year", "ledger_days": 14,
            "horizons": {5: {"gate": gate, "cut": 0, "cut_unknown": False,
                             "days": 25, "results": 400,
                             "exchanges": [{}],
                             "scope": {"venue": "okx", "contract": "BTC-okx",
                                       "quote": "USDT"},
                             "scope_fees": _passing_evidence()["cost_proof"]}}}


def test_gate_legs_come_from_the_gate_modules_own_summary():
    """Phase 3: the card's legs ARE scope_gate_summary's checks on the same
    saved evidence — the view adds no computation of its own."""
    from parlay_bot.discord_app.model_detail import _gate_legs
    from parlay_bot.perpetuals.proof_progress import scope_gate_summary

    gate = scope_gate_summary("pooled_5m_x", _passing_evidence(), selected=True)
    assert gate["qualified_paper"] is True
    text = _gate_legs(_gate_report(gate))
    assert text.count("✅") >= 5  # five legs + the verdict
    assert "**QUALIFIED (paper)**" in text

    gate = scope_gate_summary("pooled_5m_x", _passing_evidence(), selected=False)
    text = _gate_legs(_gate_report(gate))
    assert "Every leg passes in this scope, but the registry has not selected" in text
    assert "**QUALIFIED (paper)**" not in text


def test_gate_legs_name_the_first_failing_leg_from_the_summary():
    from parlay_bot.discord_app.model_detail import _gate_legs
    from parlay_bot.perpetuals.proof_progress import scope_gate_summary

    gate = scope_gate_summary(
        "pooled_5m_x", _passing_evidence(invalid_rows=2), selected=False)
    assert gate["checks"]["valid_records"] is False
    text = _gate_legs(_gate_report(gate))
    assert "⬜ Records: 2 invalid rows (needs 0)" in text
    assert "**NOT QUALIFIED** — first failing leg: records" in text
