"""Menu untangle Phase 3 (part 1): Contests, the Models scoreboard
header, the stopped record's new home, and Kalshi per-series progress.

- The Polymarket section is now Contests (market-relative only);
  the legacy key keeps resolving.
- The Models home opens with the main model's scoreboard header:
  right%, error vs base rate, the one counts chain, and the permanent
  after-cost line from the strict ledger's own report.
- The stopped trial record — which lived only in Full evidence —
  is listed on Models.
- Kalshi leads with per-series gate progress; the pooled number can
  never qualify a series.
"""
from __future__ import annotations

from parlay_bot.discord_app import trial_board
from parlay_bot.discord_app.home import _kalshi_series_lines
from parlay_bot.discord_app.performance_panels import (
    SECTIONS,
    build,
    main_after_cost_line,
    resolve_section,
)
from tests.test_performance_three_embeds import NOW, _reports, _row


def _build(section, **changes):
    reports = {**_reports(), **changes}
    return build("BTC", 5, reports, section=section, now=NOW,
                 venues=("hyperliquid",))


def _fields(embeds):
    return {f.name: f.value for f in embeds[0].fields}


def test_contests_is_the_market_relative_section_and_legacy_resolves():
    assert list(SECTIONS) == ["overview", "models", "contests", "accuracy", "health"]
    assert resolve_section("polymarket") == "contests"
    assert resolve_section("contests") == "contests"
    embeds = _build("polymarket")  # a stale menu's key lands on Contests
    assert embeds[0].title.endswith("Contests")
    assert "Market-relative contests only" in embeds[0].description
    fields = _fields(embeds)
    assert "Against the market's own odds" in fields
    assert "Polymarket contest" in fields


def test_contests_show_kalshi_only_with_a_complete_record():
    # The shared fixture carries no Kalshi record: no Kalshi field.
    assert not any("Kalshi" in name for name in _fields(_build("contests")))
    poly = {**_reports()["polymarket"],
            "kalshi": {"contracts": 420, "model_brier": .238, "market_brier": .147}}
    fields = _fields(_build("contests", polymarket=poly))
    assert "behind Kalshi's odds" in fields["Kalshi · last 7 days"]
    assert "per-series gate progress is under Markets → Kalshi" in fields["Kalshi · last 7 days"]


def test_models_home_opens_with_the_main_model_scoreboard_header():
    shadow = {"status": "NOT_PROVEN", "closed": 8100, "eligible_windows": 8800,
              "costs": {"severe": {"mean_net_bps": -81.0},
                        "conservative": {"mean_net_bps": -20.0}}}
    fields = _fields(_build("models", shadow=shadow))
    header = fields["Main model (baseline — unqualified) · last 7 days"]
    assert "Main model (baseline — unqualified): behind the base-rate forecast" in header
    assert "Counts: 16,921 issued → 16,912 settled → 16,912 scored → 16,646 decided" in header
    assert "After-cost: NOT_PROVEN · severe-cost mean -81.0 bps per trade" in header
    assert "8,100/8,800 windows with quoted exits" in header
    # Without the ledger read, the line states the gap — never a guess.
    assert main_after_cost_line({}) == "After-cost: not measured yet"
    assert main_after_cost_line({"shadow": Exception("boom")}) == \
        "After-cost: not measured yet"


def test_stopped_trial_record_lives_on_models():
    live = _row("6-year", 8, 2100, .0026, family="pooled_5m_1a10acfb6945")
    stopped = _row("Liquidity", 11, 581, -.06, family="liq_v1")
    trials = {**_reports()["trials"], "rows": [live], "all_rows": [live, stopped]}
    fields = _fields(_build("models", trials=trials))
    assert "Liquidity" in fields["🧪 Stopped trial record"]
    # Nothing stopped → no field (the shared fixture has no all_rows).
    assert "🧪 Stopped trial record" not in _fields(_build("models"))


def test_kalshi_series_lines_lead_with_gate_progress():
    by_series = {
        "KXBTC15M": {"count": 160, "days": 22, "brier_gain": .007,
                     "research_gate_passed": True},
        "KXBTC5M": {"count": 90, "days": 12, "brier_gain": -.002,
                    "research_gate_passed": False},
    }
    lines = _kalshi_series_lines(by_series)
    assert lines[0].startswith("**KXBTC15M**: 160/150 outcomes · 22/21 days")
    assert "error gain +0.007" in lines[0] and "research gate passed" in lines[0]
    assert "gate not passed yet" in lines[1]
    assert _kalshi_series_lines({}) == []
    assert _kalshi_series_lines(None) == []
    # The gate floors come from kalshi_forward itself, not a copy.
    from parlay_bot.perpetuals import kalshi_forward

    assert f"{kalshi_forward.MIN_PROSPECTIVE}" in lines[0]
    assert trial_board  # (imported for fixture parity; no-op)
