"""Menu untangle Phase 4: one name per thing, from one builder.

- venue_name() is the single source for exchange display names
  (canonical VENUE_NAMES, title-cased fallback, never the raw key).
- horizon_label() is the single horizon formatter (prose / adjective
  / compact), with 60 minutes always "1 hour"/"1-hour"/"60m" by mode.
- model_league.label() names pooled contest entries by their horizon
  ("Pooled 5m") — never a slice of the weights SHA ("Pooled 5ee9").
- The proving tier carries ONE label everywhere: the Models field
  name matches the tier's own head line, "PROVING — not qualified".
"""
from __future__ import annotations

from parlay_bot.discord_app.data_dashboard import horizon_label, venue_name
from parlay_bot.perpetuals import model_league


def test_venue_name_is_canonical():
    assert venue_name("dydx") == "dYdX"
    assert venue_name("deribit") == "Deribit Perpetuals"
    assert venue_name("hyperliquid") == "Hyperliquid"
    assert venue_name("okx") == "OKX Swaps"
    # Unknown keys title-case; the raw key never renders as-is.
    assert venue_name("some_new_venue") == "Some New Venue"
    assert venue_name("") == ""


def test_horizon_label_modes():
    assert horizon_label(5) == "5 minutes"
    assert horizon_label(15) == "15 minutes"
    assert horizon_label(60) == "1 hour"
    assert horizon_label(5, "adjective") == "5-minute"
    assert horizon_label(60, "adjective") == "1-hour"
    assert horizon_label(5, "compact") == "5m"
    assert horizon_label(60, "compact") == "60m"
    assert horizon_label("soon") == "soon"


def test_pooled_contest_names_carry_no_sha_tail():
    sha = "a" * 64
    assert model_league.label(f"pooled:pooled_5m_1a10acfb6945@{sha}") == "Pooled 5m"
    assert model_league.label(f"pooled:pooled_15m_6adb1c2d3e4f@{sha}") == "Pooled 15m"
    assert model_league.label(f"pooled:pooled_60m_af4523456789@{sha}") == "Pooled 60m"
    assert model_league.label(f"pooled:unparseable@{sha}") == "Pooled model"
    for horizon in (5, 15, 60):
        name = model_league.label(f"pooled:pooled_{horizon}m_1a10acfb6945@{sha}")
        assert sha[:8] not in name and "1a10" not in name
    # The known contest models keep their names.
    assert model_league.label(model_league.BOOK) == "Book logistic"
    assert model_league.label(model_league.LAG) == "Odds-lag learner"


def test_proving_label_is_one_form_on_the_models_field():
    from parlay_bot.discord_app.performance_panels import build
    from tests.test_menu_phase1_dedup import _fixture
    from tests.test_performance_three_embeds import NOW

    embeds = build("BTC", 5, _fixture(), section="models", now=NOW,
                   venues=("hyperliquid",))
    names = [f.name for f in embeds[0].fields]
    assert "🔬 PROVING — not qualified" in names
    assert "🔬 Proving — not qualified" not in names
