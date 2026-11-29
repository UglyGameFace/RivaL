"""Phase 2 / B3: the venue readiness headline must be the selected
exchange's own numbers, not the cross-exchange max aggregates.

Before the fix, readiness_card always headlined best_live_streak /
best_causal_5m / best_evaluated_5m (max across venues), so the
"Which exchange is blocked?" view showed identical numbers for every
exchange. Now the venue card reads only that venue's stream record,
and the aggregate card labels its bests as best-across-exchanges.
"""
from __future__ import annotations

from parlay_bot.discord_app.answer_cards import readiness_card


def _readiness() -> dict:
    return {
        "eligible": 0, "configured": 2,
        "best_live_streak": 130, "best_causal_5m": 120,
        "best_evaluated_5m": 45, "min_live_bars": 150,
        "min_evaluations": 50, "stale_or_blocked": 0, "waiting_history": 2,
        "streams": [
            {"venue": "binance", "status": "needs_live_history",
             "observations": 180, "recent_live_streak": 130,
             "causal_5m": 120, "causal_15m": 100,
             "evaluated_5m": 45, "evaluated_15m": 40},
            {"venue": "hyperliquid", "status": "needs_live_history",
             "observations": 40, "recent_live_streak": 12,
             "causal_5m": 3, "causal_15m": 2,
             "evaluated_5m": 0, "evaluated_15m": 0},
        ],
    }


def test_venue_headline_uses_the_selected_venues_own_numbers():
    card = readiness_card(_readiness(), venue="hyperliquid")
    value = card.field_value()
    assert "Not yet — hyperliquid cannot predict yet." in value
    assert "its streak is 12" in value
    assert "hyperliquid 5m causal samples: 3, evaluated 0." in value
    assert "130" not in value  # binance's streak must not leak in


def test_venue_headlines_differ_between_venues():
    binance = readiness_card(_readiness(), venue="binance").field_value()
    hyper = readiness_card(_readiness(), venue="hyperliquid").field_value()
    assert binance != hyper
    assert "its streak is 130" in binance
    assert "binance 5m causal samples: 120, evaluated 45." in binance


def test_eligible_venue_says_yes_with_its_own_numbers():
    readiness = _readiness()
    readiness["streams"][1]["status"] = "eligible_shadow"
    readiness["streams"][1]["recent_live_streak"] = 160
    value = readiness_card(readiness, venue="hyperliquid").field_value()
    assert "Yes — hyperliquid can predict." in value
    assert "hyperliquid live streak: 160 candles (needs 150)." in value


def test_unconfigured_venue_borrows_nothing():
    value = readiness_card(_readiness(), venue="bybit").field_value()
    assert "bybit is not configured for this market." in value
    assert "130" not in value and "120" not in value


def test_aggregate_card_labels_its_bests_as_cross_exchange():
    value = readiness_card(_readiness()).field_value()
    assert "the longest streak on any exchange is 130" in value
    assert "Best 5m causal samples on any exchange: 120" in value
