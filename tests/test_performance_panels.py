"""Default mobile overview, scoped tabs and a visible XMarket lifecycle."""
from __future__ import annotations

import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from parlay_bot.discord_app import home as home_module
from parlay_bot.discord_app.performance_panels import SECTIONS, build
from tests.test_performance_overview import _close, _make_home, _patch_live_reads
from tests.test_performance_three_embeds import NOW, _reports


def _xmarket():
    return {"status": "recorded", "asset": "BTC", "checked_at": NOW.isoformat(), "scopes": [
        {"horizon_minutes":5,"status":"no_qualifying_fit","usable_imports":0,
         "issued_24h":0,"settled_24h":0},
        {"horizon_minutes":15,"status":"shadowing","usable_imports":1,
         "issued_24h":26,"settled_24h":12},
        {"horizon_minutes":60,"status":"shadowing","usable_imports":1,
         "issued_24h":10,"settled_24h":0},
    ]}


def _build(section="overview", horizon=5, **changes):
    reports = {**_reports(), "xmarket": _xmarket(), **changes}
    return build("BTC", horizon, reports, section=section, now=NOW,
                 venues=("hyperliquid",), details_renderer=home_module.performance_embeds)


def _text(embeds):
    return "\n".join(str(e.to_dict()) for e in embeds)


def test_mobile_overview_is_compact_and_xmarket_lives_on_models_only():
    # Menu untangle Phase 1: the XMarket block has ONE home — the
    # Models view. The Overview no longer repeats it.
    embeds = _build()
    assert len(embeds) == 1 and len(embeds[0]) < 2200
    text = _text(embeds)
    assert "Main model: behind the base-rate forecast" in text
    assert "Polymarket · last 7 days" in text
    assert "XMarket" not in text
    assert "```" not in text and "Model Lab" not in text
    assert "Getting more accurate?" not in text
    models = _text(_build("models"))
    assert "5m** — no qualifying fit" in models
    assert "15m** — shadowing · 26 issued / 12 graded" in models
    assert "60m** — shadowing · 10 issued / 0 graded" in models
    assert "Qualified imports are on **15m/60m**" in models
    health = _text(_build("health"))
    assert "XMarket" not in health


def test_market_tabs_keep_baselines_and_data_separate():
    accuracy = _text(_build("accuracy"))
    poly = _text(_build("polymarket"))
    assert "0.251" in accuracy and "0.250" in accuracy
    assert "Polymarket" not in accuracy
    assert "0.233" in poly and "0.231" in poly
    assert "Up/down calls" not in poly and "main model" not in poly.lower()
    assert "Kalshi" not in _text(_build("polymarket", polymarket={
        **_reports()["polymarket"], "kalshi": {"contracts": 12}}))


def _field(embeds, name):
    return next(f.value for f in embeds[0].fields if f.name == name)


def test_overview_leads_with_the_polymarket_verdict():
    embeds = _build()
    assert embeds[0].description.startswith(
        "**No edge yet: Polymarket's odds are still more accurate.**")
    assert "Main model" not in embeds[0].description


def test_overview_leads_with_the_ahead_verdict_when_polymarket_is_ahead():
    polymarket = {**_reports()["polymarket"], "forward_brier": .229}
    embeds = _build(polymarket=polymarket)
    assert embeds[0].description.startswith(
        "**Ahead of Polymarket's odds so far, but not proven yet.**")


def test_overview_demotes_the_exchange_line_to_its_field():
    embeds = _build()
    value = _field(embeds, "Exchange model · last 7 days")
    assert value.startswith("Main model: behind the base-rate forecast")
    assert "graded calls" in value and "Probability error" in value


def test_overview_polymarket_field_states_the_after_fee_gap_plainly():
    embeds = _build()
    value = _field(embeds, "Polymarket · last 7 days")
    assert "Behind market odds" in value and "Probability error" in value
    assert "After-fee money result: not measured yet" in value


def test_accuracy_section_still_leads_with_the_exchange_headline():
    embeds = _build("accuracy")
    assert embeds[0].description.startswith("**Main model: behind the base-rate forecast.**")


def test_selector_holds_exactly_five_sections_and_legacy_keys_resolve():
    # Product pass PR-5: one results surface, five selector entries.
    from parlay_bot.discord_app.performance_panels import resolve_section

    assert list(SECTIONS) == ["overview", "models", "contests", "accuracy", "health"]
    assert resolve_section("polymarket") == "contests"
    assert resolve_section("exchanges") == "accuracy"
    assert resolve_section("details") == "details"
    assert resolve_section("overview") == "overview"
    assert resolve_section("nonsense") is None
    # A stale menu's old key renders the consolidated section, not a
    # dead one: identical output to the new key.
    assert _text(_build("exchanges")) == _text(_build("accuracy"))


def test_models_show_a_new_xmarket_before_hourly_comparison_catches_up():
    text = _text(_build("models", horizon=15))
    assert "XMarket comparison pending" in text
    assert "Forecasts are recorded" in text and "26 issued / 12 graded" in text


def test_full_evidence_remains_available_and_keeps_discord_limits():
    embeds = _build("details")
    assert len(embeds) == 3
    assert "Scoreboard" in _text(embeds)
    # Phase 1 dedup: Full evidence no longer repeats the XMarket
    # block, the trial table or the contest table.
    text = _text(embeds)
    assert "XMarket activity" not in text and "XMarket lifecycle" not in text
    assert "🎲 Polymarket contest" not in text
    assert sum(map(len, embeds)) <= 5900
    assert all(len(f.value) <= 1024 for e in embeds for f in e.fields)


def test_baseline_comparison_never_claims_a_temporal_improvement_test():
    text = _text(_build("health"))
    assert "Baseline skill:" in text
    assert "has not passed the base-rate and coin-flip checks" in text
    assert "Improvement over time:" in text
    assert "not measured by this check" in text
    assert "not established by this baseline comparison" not in text
    assert "Getting more accurate?" not in text


def test_overview_withholds_accuracy_when_graded_counts_contradict_scored_counts():
    exchange = _reports()["exchange"]
    exchange["last_7d"][5]["scored"] = 1
    text = _text(_build(exchange=exchange))
    assert "Exchange counts need checking" in text
    assert "Right **" not in text


def test_failed_or_stale_xmarket_reads_cannot_turn_into_no_models():
    # The XMarket block's one home is the Models view, so the failure
    # and stale states surface there.
    failed = _text(_build("models", xmarket=RuntimeError("private data must not leak")))
    assert "lifecycle unavailable" in failed and "private data must not leak" not in failed
    stale = _text(_build("models", _stale={"xmarket":timedelta(minutes=7)}))
    assert "OLD COPY" in stale and "not live" in stale


@pytest.mark.asyncio
async def test_default_home_is_one_overview_and_skips_unrelated_slow_readers(tmp_path, monkeypatch):
    bot, home = _make_home(tmp_path)
    _patch_live_reads(monkeypatch)
    monkeypatch.setattr(home_module, "_xmarket_record", lambda *_: _xmarket())

    def unrelated(*_):
        raise AssertionError("overview must not query this detail")

    monkeypatch.setattr(home_module, "_performance_benefit", unrelated)
    monkeypatch.setattr(home_module, "_calibration_record", unrelated)
    monkeypatch.setattr(home_module, "_best_record", unrelated)
    try:
        assert home.performance_section == "overview"
        reports = await home._performance_reports()
        assert set(reports) == {"exchange", "polymarket", "trials", "xmarket", "cycles"}
        embeds = await home.render_embeds()
        assert len(embeds) == 1 and "Overview" in embeds[0].title
        home.research_factory = lambda _owner: object()
        home._buttons()
        rows = [c.row for c in home.children if isinstance(c, home_module.discord.ui.Button)]
        # PR-5: the utility row carries four short buttons (After-Cost
        # Check, Full evidence, Home, Back); every other row stays at 3.
        assert all(rows.count(row) <= 4 for row in set(rows))
        select = next(c for c in home.children if c.custom_id.endswith("performance-section"))
        assert {o.value for o in select.options} == set(SECTIONS)
        home.performance_section = "models"
        home._performance_refresh = True
        fresh = home._display_generation()
        assert fresh.performance_section == "models" and fresh._performance_refresh
        fresh.stop()
    finally:
        await _close(bot, home)


@pytest.mark.asyncio
async def test_refresh_reads_new_lifecycle_and_keeps_the_selected_view(tmp_path, monkeypatch):
    bot, home = _make_home(tmp_path)
    _patch_live_reads(monkeypatch)
    calls = []
    monkeypatch.setattr(home_module, "_xmarket_record", lambda *_: calls.append(1) or _xmarket())
    try:
        home.performance_section = "models"
        await home._performance_reports()
        await home._performance_reports()
        assert len(calls) == 1
        home.redraw = AsyncMock()
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()))
        await home.act(interaction, "performance")
        assert home._performance_refresh and home.performance_section == "models"
        await home._performance_reports()
        assert len(calls) == 2
    finally:
        await _close(bot, home)


@pytest.mark.asyncio
async def test_full_evidence_button_opens_the_detailed_tables(tmp_path, monkeypatch):
    # PR-5: Full evidence is no longer a selector entry; its own button
    # on the Performance page opens it (one tap from the page).
    bot, home = _make_home(tmp_path)
    _patch_live_reads(monkeypatch)
    try:
        home.navigate("performance")
        home._buttons()
        labels = [c.label for c in home.children
                  if isinstance(c, home_module.discord.ui.Button)]
        assert "Full evidence" in labels
        home.redraw = AsyncMock()
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()))
        await home.act(interaction, "full-evidence")
        assert home.page == "performance" and home.performance_section == "details"
        embeds = await home.render_embeds()
        assert len(embeds) == 3 and "Scoreboard" in _text(embeds)
    finally:
        await _close(bot, home)


@pytest.mark.asyncio
async def test_xmarket_is_rechecked_after_a_minute_and_missing_reads_are_not_cached(
        tmp_path, monkeypatch):
    bot, home = _make_home(tmp_path)
    _patch_live_reads(monkeypatch)
    calls = []
    # Anchor the fake clock at the real monotonic time, not an arbitrary
    # small value: _cached_page_read evicts the oldest entry when the
    # shared 256-entry cache is full, so entries stamped 1000.0 look
    # older than every real-clock entry and get evicted between reads.
    clock = [time.monotonic()]
    monkeypatch.setattr(home_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def read(*_):
        calls.append(1)
        return {"status": "unavailable", "partial": True} if len(calls) == 1 else _xmarket()

    monkeypatch.setattr(home_module, "_xmarket_record", read)
    home.performance_section = "models"
    try:
        await home._performance_reports()
        await home._performance_reports()
        assert len(calls) == 2
        await home._performance_reports()
        assert len(calls) == 2
        clock[0] += 61
        await home._performance_reports()
        assert len(calls) == 3
    finally:
        await _close(bot, home)


def test_page_cache_pressure_keeps_just_fetched_xmarket_read(monkeypatch):
    """Crossing 256 shared entries must not discard the active sibling read."""
    from types import SimpleNamespace

    cache = {}
    market = object()
    monkeypatch.setattr(home_module, "_PAGE_READ_CACHE", cache)
    monkeypatch.setattr(home_module, "time", SimpleNamespace(monotonic=lambda: 1000.))
    monkeypatch.setattr(home_module.screen_snapshots, "remember", lambda *_: None)
    # The old clear-all policy dropped fresh entries after the third
    # concurrent reader pushed this cache over the limit.
    for index in range(255):
        cache[("old", index)] = (float(index), market, {"status": "recorded"})
    calls = []

    def xmarket(_market, _asset, _horizon):
        calls.append("xmarket")
        return {"status": "recorded"}

    def trial(_market, _asset, _horizon):
        calls.append("trial")
        return {"status": "recorded"}

    def best(_market, _asset, _horizon):
        calls.append("best")
        return {"status": "recorded"}

    for reader in (xmarket, trial, best):
        home_module._cached_page_read(reader, market, "BTC", 0)
    home_module._cached_page_read(xmarket, market, "BTC", 0)
    assert calls == ["xmarket", "trial", "best"]
    assert len(cache) == 256
