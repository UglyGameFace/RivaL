"""Bot Performance sections: every number from the old card, carried.

Fixture numbers mirror the owner's Nov 11 screenshot (BTC 5-min) so the
tests prove the section layout carries the same data — they are test
data, not production values: the page still computes everything from
its readers. (This file began as the three-embed Full-evidence suite;
Phase 3 cut Full evidence, so the carriage guarantee now runs over the
five section builds. The fixtures stay here because the panel suites
import them.)
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from parlay_bot.discord_app.performance_panels import build as _section_build
from parlay_bot.discord_app.trial_board import TrialRow
from tests.test_performance_overview import (
    _all_fields,
    _close,
    _make_home,
    _patch_live_reads,
)

NOW = datetime.now(UTC)


def _row(name, days, results, gain, *, calls=0, right=0, ahead=0, exchanges=1,
         after_fees=None, family=""):
    return TrialRow(name=name, days=days, results=results, gain=gain, ahead=ahead,
                    exchanges=exchanges, stopped=0, passed=False,
                    after_fees_bps=after_fees, family=family, calls=calls, right=right)


def _reports():
    bands = [
        {"low": .50, "high": .55, "n": 8977, "said": .52, "came_true": 4668,
         "happened": .52},
        {"low": .55, "high": .60, "n": 5427, "said": .57, "came_true": 2931,
         "happened": .54},
        {"low": .60, "high": .65, "n": 1750, "said": .62, "came_true": 945,
         "happened": .54},
        {"low": .65, "high": 1.0, "n": 492, "said": .67, "came_true": 256,
         "happened": .52},
    ]
    regimes = {
        "quiet": {"n": 10910, "came_true": 5684, "hit_rate": .521, "brier": .2504,
                  "baseline_brier": .25},
        "normal": {"n": 5530, "came_true": 2997, "hit_rate": .542, "brier": .2519,
                   "baseline_brier": .25},
        "turbulent": {"n": 206, "came_true": 138, "hit_rate": .67, "brier": .2308,
                      "baseline_brier": .25},
    }
    trials = [
        _row("6-year", 8, 2100, .0026, calls=2000, right=1080, ahead=1, exchanges=6,
             after_fees=.5, family="pooled_5m_1a10acfb6945"),
        _row("Calibrated", 8, 1900, .0019, calls=1900, right=1007),
        _row("Fast trend", 3, 140, .006, calls=140, right=84),
        _row("Trend learn", 3, 140, .0071, calls=140, right=83),
        _row("Trend-only", 4, 200, 0.0, calls=200, right=122),
        _row("Cross-all", 0, 0, None, calls=100, right=47),
        _row("Naive Bayes", 12, 2900, -.0053, calls=2900, right=1508),
        _row("Nearest-21", 12, 2900, -.0066, calls=2900, right=1479),
    ]
    best = {
        5: _row("Trend learn", 3, 140, .0071),
        15: _row("6-year", 8, 696, .008),
        60: _row("6-year", 8, 171, .0234),
    }
    return {
        "polymarket": {
            "settled_forward_contracts": 2001,
            "learned_contracts": 3408,
            "forward_brier": .233, "market_baseline_brier": .231,
            "pooled": {"contracts": 1938, "model_brier": .250, "market_brier": .230,
                       "real_value_bets": 1023, "real_value_bet_wins": 344,
                       "real_return_per_dollar_after_fees": -.121},
        },
        "exchange": {"last_7d": {5: {
            "decided": 16646, "correct": 8820, "hit_rate": 8820 / 16646,
            "issued": 16921, "settled": 16912, "brier": .251,
            "baseline_brier": .250, "venues": 9,
        }}},
        "calibration": {"bands": bands, "regimes": regimes},
        "trials": {"rows": trials, "markets": 8, "trials": 115, "passed": 0,
                   "stops": 102, "venues": ["hyperliquid"], "partial": False},
        "best": {"best": best, "lab": {"15": {
            "tried": True, "active": [1] * 12, "closed": 0,
            "best": {"family": "lab_15m_2e87c2", "fitness": 1.0}}}},
        "contest": [
            {"model": "book-logistic-v1", "label": "Book logistic", "contracts": 1500,
             "trades": 800, "improvement": -.0026, "net_per_contract": -.009,
             "significant": False},
            {"model": "pooled-5ee9-v1", "label": "Pooled 5ee9", "contracts": 1500,
             "trades": 800, "improvement": -.0594, "net_per_contract": -.038,
             "significant": False},
            {"model": "digital-gbm-ewma-v1", "label": "GBM + EWMA", "contracts": 297,
             "trades": 150, "improvement": -.0232, "net_per_contract": -.036,
             "significant": False},
            {"model": "queue-pressure-v1", "label": "Queue pressure", "contracts": 297,
             "trades": 150, "improvement": -.0214, "net_per_contract": -.034,
             "significant": False},
            {"model": "jump-diffusion-v1", "label": "Jump diffusion", "contracts": 296,
             "trades": 150, "improvement": -.0239, "net_per_contract": -.034,
             "significant": False},
            {"model": "digital-odds-lag-logistic-v1", "label": "Odds-lag learner",
             "contracts": 63, "trades": 30, "improvement": -.0058,
             "net_per_contract": -.043, "significant": False},
        ],
        "benefit": {"status": "not_improving", "targets": 3263, "days": 12},
        "cycles": {
            "forecast": {"status": "recorded", "checked_at": NOW, "issued": 20,
                         "expired": 0},
            "learning": {"status": "recorded", "checked_at": NOW, "math_ok": True,
                         "model_review_ok": True, "issued": 5, "settled": 4},
        },
        "coverage": {"cycles": 279, "expired": 458, "issued": 9000},
        "feeds": [{"asset": "BTC", "venue": "hyperliquid", "status": "ok",
                   "last_success_at": NOW.isoformat(),
                   "last_candle_close": (NOW - timedelta(minutes=5)).isoformat()}],
        "intelligence": {
            "latest": {"issued_at": (NOW - timedelta(days=4)).isoformat(),
                       "stances": {5: ("—", "none")}},
            "report": {"followed": 95, "followed_hit_rate": .54, "abstained": 2},
        },
    }


def _sections(**changes):
    reports = {**_reports(), **changes}
    return {section: _section_build("BTC", 5, reports, section=section,
                                    now=NOW, venues=("hyperliquid",))
            for section in ("overview", "models", "contests", "accuracy", "health")}


def _all_text(sections):
    return "\n".join(str(e.to_dict()) for embeds in sections.values() for e in embeds)


def test_sections_carry_every_number_from_the_old_card():
    # Phase 3: Full evidence is cut; the carriage guarantee now runs
    # over the five sections. Every number the old card showed must
    # appear on exactly the surfaces the dedup suite pins down.
    sections = _sections()
    text = _all_text(sections)
    # Scoreboard (Overview): market-relative verdicts and counts.
    for needle in ("0.233 vs 0.231", "2,001 contracts",
                   "3,408 past contracts studied", "0.250 vs 0.230",
                   "344/1023", "53.0%", "8,820 of 16,646 graded calls"):
        assert needle in text, needle
    # Calibration bands + conditions (Accuracy).
    for calls in ("8,977", "5,427", "1,750", "492"):
        assert calls in text
    for row in ("Quiet", "Normal", "Turbulent", "67.0%", "+19.2", "206"):
        assert row in text
    # Leaders + lab (Models).
    assert "**5m** · **Trend learn** +7.1 edge · 140 results over 3 days, not proven yet" in text
    assert "**15m** · **6-year** +8.0 edge · 696 results over 8 days, not proven yet" in text
    assert "**60m** · **6-year** +23.4 edge · 171 results over 8 days, not proven yet" in text
    # Lab issuance is off at the shipped defaults (the lab classes
    # were retired with the dead promotion trial, 2026-12-12), so the
    # lab line states the freeze instead of implying live testing.
    assert "paused — issuance is off" in text
    assert "its 12 open designs are frozen" in text
    assert "0 closed so far" in text
    assert "Lab 2e87c2" not in text
    # Contest table (Contests).
    assert "Pooled 5ee9" in _all_text({"c": sections["contests"]})
    # Health.
    assert "279/288 cycles in 24h" in text
    assert "3,263 results over 12 days" in text


def test_section_embeds_fit_discord_limits_with_no_mid_word_cut():
    for embeds in _sections().values():
        for embed in embeds:
            assert len(embed) <= 6000
            for field in embed.fields:
                assert len(field.value) <= 1024
                assert "…" not in field.value   # nothing was truncated to fit
                for block in field.value.split("```")[1::2]:
                    assert max(len(line) for line in block.splitlines()) <= 35


def test_a_stale_trials_read_marks_only_the_trials_fields():
    reports = _reports()
    stopped = _row("Stopped one", 2, 90, -.001, calls=90, right=40,
                   family="stopped_family")
    reports["trials"] = {**reports["trials"],
                         "all_rows": [*reports["trials"]["rows"], stopped]}
    reports["_stale"] = {"trials": timedelta(minutes=30)}
    models = _section_build("BTC", 5, reports, section="models", now=NOW,
                            venues=("hyperliquid",))
    stopped_field = next(f for f in models[0].fields
                         if f.name.startswith("🧪 Stopped trial record"))
    assert stopped_field.name.endswith("⏳ OLD COPY")
    assert stopped_field.value.startswith("**⏳ Old copy from 30 min ago, not live.**")
    assert "Stopped one" in stopped_field.value
    overview = _section_build("BTC", 5, reports, section="overview", now=NOW,
                              venues=("hyperliquid",))
    # Only trials-sourced fields carry the mark there — the exchange
    # scoreboard (a different reader) stays unmarked.
    assert not any(f.name.endswith("OLD COPY") for f in overview[0].fields
                   if "Exchange model" in f.name)


def test_health_section_renders_without_a_contest():
    reports = _reports()
    del reports["contest"]
    health = _section_build("BTC", 5, reports, section="health", now=NOW,
                            venues=("hyperliquid",))
    fields = _all_fields(health)
    assert "Running and baseline checks" in fields
    assert "🎲 Polymarket contest" not in fields


@pytest.mark.asyncio
async def test_render_embeds_sends_one_embed_for_the_performance_page(
        tmp_path, monkeypatch):
    bot, home = _make_home(tmp_path, section="details")
    _patch_live_reads(monkeypatch)
    try:
        embeds = await home.render_embeds()
        # A stale "details" section lands on Models (Full evidence cut).
        assert len(embeds) == 1
        assert embeds[0].title.endswith("Models")
    finally:
        await _close(bot, home)


@pytest.mark.asyncio
async def test_render_embeds_still_sends_one_embed_for_other_pages(tmp_path, monkeypatch):
    bot, home = _make_home(tmp_path, section="details")
    _patch_live_reads(monkeypatch)
    try:
        home.navigate("help")
        embeds = await home.render_embeds()
        assert len(embeds) == 1 and embeds[0].title == "❓ Getting Started"
    finally:
        await _close(bot, home)


def test_models_card_uses_the_saved_lab_design_name(monkeypatch):
    from parlay_bot.perpetuals import model_lab

    family = model_lab.family_of(model_lab.SEEDS[0], 15)
    monkeypatch.setattr(model_lab, "_GENOMES", {
        family: model_lab.canonical(model_lab.SEEDS[0], 15)})
    reports = _reports()
    reports["best"]["lab"]["15"]["best"]["family"] = family
    embeds = _section_build("BTC", 5, reports, section="models", now=NOW,
                            venues=("hyperliquid",))
    lab = _all_fields(embeds)["Model Lab"]
    assert "**Price+vol+volume+RSI/MACD · steady** on 15-min" in lab
    assert "Lab " + family.rsplit("_", 1)[-1][:6] not in lab
