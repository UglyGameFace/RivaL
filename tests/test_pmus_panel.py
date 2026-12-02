"""The /pmus panel (PMUS lane slice 3, 2026-12-01).

Mirrors test_stock_panel.py: the panel reads only the lane's own
tables, renders ONE embed built from small modules (one field per
block, short labels + numbers, no paragraph walls), carries the
PROVING headline, shows gate progress against the floors, and
reports 0 promoted (the gate writes nothing; would_promote is a
report-only note).
"""
from datetime import UTC, datetime

from parlay_bot.discord_app.pmus_panel import (
    MAX_RENDER_LINES,
    build_pmus_embed,
    read_pmus_panel,
    render_text,
)
from parlay_bot.perpetuals.pmus_calls import PmusCalls
from parlay_bot.perpetuals.pmus_outcomes import PmusOutcomeSettler
from parlay_bot.perpetuals.pmus_updown import PmusUpDownRecorder
from parlay_bot.storage.hot import SQLiteHotStore

T0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)
STAMP = "2026-12-01T15:00:00+00:00"
WINDOW_END = "2026-12-01T15:15:00+00:00"

MODULE_HEADERS = ("Score", "Families", "Gate progress", "Promoted")


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "pmus.sqlite")


def _init(store):
    PmusUpDownRecorder(store).initialize()
    PmusCalls(store).initialize()
    PmusOutcomeSettler(store).initialize()


def _market(store, *, slug, family, asset):
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_markets (slug, market_id, family, "
            "asset, horizon, window_start, window_end, index_symbol, "
            "price_to_beat, rounding_dp, settlement_source, "
            "fee_coefficient, contract_terms_url, title, rules_sha256, "
            "discovered_at) VALUES (?, ?, ?, ?, '15m', ?, ?, NULL, "
            "100.0, 2, 'test pin', 0.095, NULL, 'title', NULL, ?)",
            (slug, slug, family, asset, STAMP, WINDOW_END, STAMP))
        return conn.execute(
            "SELECT market_key FROM rival_pmus_markets WHERE slug = ?",
            (slug,)).fetchone()["market_key"]


def _call(store, call_id, market_key, *, outcome=None):
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_pmus_calls (call_id, market_key, model, "
            "issued_at, direction, probability_up, probability, "
            "market_price_at_issue, price_kind, price_to_beat, "
            "underlying_level, reference_kind, features_json, "
            "features_sha256) VALUES (?, ?, 'pmus-baseline-v1', ?, "
            "'up', 0.6, 0.6, 0.55, 'mid', 100.0, 101.0, "
            "'coinbase_spot_proxy', NULL, NULL)",
            (call_id, market_key, STAMP))
        if outcome is not None:
            value = {"win": 1.0, "loss": 0.0, "push": 0.5}[outcome]
            conn.execute(
                "INSERT INTO rival_pmus_grades (call_id, market_key, "
                "graded_at, venue_result, outcome, outcome_value, "
                "brier_model, brier_market, edge_vs_market, "
                "fee_coefficient_used, fee_at_issue, after_cost_edge) "
                "VALUES (?, ?, ?, 'Up', ?, ?, 0.1, 0.2, 0.1, 0.095, "
                "0.01, 0.05)",
                (call_id, market_key, STAMP, outcome, value))


def _seed(store) -> None:
    _init(store)
    btc1 = _market(store, slug="btc-1", family="crypto_updown",
                   asset="BTC")
    btc2 = _market(store, slug="btc-2", family="crypto_updown",
                   asset="BTC")
    eth = _market(store, slug="eth-1", family="crypto_updown",
                  asset="ETH")
    oil = _market(store, slug="wti-1", family="oil_updown", asset="WTI")
    _call(store, 1, btc1, outcome="win")
    _call(store, 2, btc2, outcome="loss")
    _call(store, 3, eth, outcome="push")
    _call(store, 4, oil)  # issued, not graded yet


def _render(store):
    return render_text(build_pmus_embed(read_pmus_panel(store, T0)))


def test_panel_reads_scopes_from_pmus_tables_only(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    data = read_pmus_panel(store, T0)
    by_scope = {s["scope"]: s for s in data["scopes"]}
    assert set(by_scope) == {
        "crypto_updown:BTC", "crypto_updown:ETH", "oil_updown"}
    btc = by_scope["crypto_updown:BTC"]
    assert (btc["issued"], btc["graded"], btc["wins"], btc["losses"],
            btc["pushes"]) == (2, 2, 1, 1, 0)
    assert (btc["settled"], btc["days"]) == (2, 1)
    eth = by_scope["crypto_updown:ETH"]
    assert (eth["issued"], eth["graded"], eth["pushes"],
            eth["settled"]) == (1, 1, 1, 0)
    oil = by_scope["oil_updown"]
    assert (oil["issued"], oil["graded"]) == (1, 0)
    assert data["totals"] == {
        "issued": 4, "graded": 3, "wins": 1, "losses": 1, "pushes": 1}
    # Scope order: crypto per coin first, then oil, then gas.
    assert [s["scope"] for s in data["scopes"]] == [
        "crypto_updown:BTC", "crypto_updown:ETH", "oil_updown"]
    assert data["promoted"] == 0 and data["would_promote"] == []


def test_render_is_modular_one_field_per_block(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    embed = build_pmus_embed(read_pmus_panel(store, T0))
    headers = [f.name for f in embed.fields]
    assert headers == list(MODULE_HEADERS)
    text = render_text(embed)
    assert len(text.splitlines()) <= MAX_RENDER_LINES
    assert "PROVING — still learning, not proven yet" in text
    assert "never place bets" in text


def test_render_shows_score_families_and_gate_progress(tmp_path):
    store = _store(tmp_path)
    _seed(store)
    text = _render(store)
    assert "4 calls · 3 graded · 1W-1L · 1 pushes" in text
    assert "BTC: 2 calls · 2 graded · 1W-1L · 0 pushes" in text
    assert "Oil: 1 calls · 0 graded · 0W-0L · 0 pushes" in text
    assert "BTC: settled 2/150 · days 1/21" in text
    assert "ETH: settled 0/150 · days 0/21" in text
    assert "Promoted: 0" in text
    assert "would promote" not in text


def test_panel_empty_store_renders_honest_state(tmp_path):
    store = _store(tmp_path)
    _init(store)
    data = read_pmus_panel(store, T0)
    assert data["scopes"] == []
    assert data["totals"]["issued"] == 0
    text = _render(store)
    assert "No calls yet" in text
    assert "PROVING — still learning, not proven yet" in text
    assert "Promoted: 0" in text
    assert len(text.splitlines()) <= MAX_RENDER_LINES


def test_panel_tolerates_missing_tables(tmp_path):
    store = _store(tmp_path)
    data = read_pmus_panel(store, T0)
    assert data["scopes"] == [] and data["totals"]["issued"] == 0
    text = _render(store)
    assert "No calls yet" in text
