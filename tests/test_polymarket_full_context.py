"""Full-context Polymarket shadow challenger: complete data, real learning.

The challenger must (a) build 20 features = book 10 + oracle 3 + perp
estate 7 from already-collected rows, (b) update its own weights ONLY from
terminal payout outcomes, and (c) stay shadow (promoted is always False).
"""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_full_context import (
    FEATURE_CONTRACT,
    MIN_LABELS,
    MODEL,
    PolymarketFullContextChallenger,
    full_context_features,
    perp_context_features,
)
from parlay_bot.perpetuals.polymarket_oracle import OracleReference
from parlay_bot.storage.hot import SQLiteHotStore
from tests.test_polymarket_oracle_challenger import current_inputs


def seed_estate(store, now):
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS perp_market_candles (
                venue TEXT NOT NULL, contract TEXT NOT NULL, quote TEXT NOT NULL,
                interval_minutes INTEGER NOT NULL, opened_at TEXT NOT NULL,
                closed_at TEXT NOT NULL, first_observed_at TEXT NOT NULL,
                open_price DOUBLE PRECISION NOT NULL, high_price DOUBLE PRECISION NOT NULL,
                low_price DOUBLE PRECISION NOT NULL, close_price DOUBLE PRECISION NOT NULL,
                volume_base DOUBLE PRECISION NOT NULL, trades INTEGER NOT NULL,
                PRIMARY KEY (venue,contract,quote,interval_minutes,opened_at)
            );
            CREATE TABLE IF NOT EXISTS perp_market_contexts (
                venue TEXT NOT NULL, contract TEXT NOT NULL, quote TEXT NOT NULL,
                observed_at TEXT NOT NULL, mark_price DOUBLE PRECISION NOT NULL,
                oracle_price DOUBLE PRECISION NOT NULL, funding_rate DOUBLE PRECISION NOT NULL,
                open_interest_base DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (venue,contract,quote,observed_at)
            );
        """)
        closed = (now - timedelta(minutes=2)).isoformat()
        opened = (now - timedelta(minutes=7)).isoformat()
        for venue, contract, close in (
            ("binance", "BTCUSDT", 65100.), ("hyperliquid", "BTC", 65200.),
            ("okx", "BTC-USDT-SWAP", 65050.),
        ):
            conn.execute(
                """INSERT INTO perp_market_candles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (venue, contract, "USDT", 5, opened, closed, closed,
                 65000., 65300., 64900., close, 10., 100),
            )
            conn.execute(
                """INSERT INTO perp_market_contexts VALUES (?,?,?,?,?,?,?,?)""",
                (venue, contract, "USDT", closed, close + 10., close,
                 0.0001, 12000000.),
            )


def test_full_context_features_are_20_and_use_perp_estate(tmp_path):
    now = datetime(2026, 10, 30, 12, 0, 15, tzinfo=UTC)
    store = SQLiteHotStore(tmp_path / "fullctx.sqlite")
    market, ref = current_inputs(now)
    bare = full_context_features(store, market, ref, now=now)
    assert len(bare) == 20 and MODEL.endswith("v1") and FEATURE_CONTRACT.endswith("v1")
    assert bare[13:] == (0., 0., 0., 0., 0., 0., 0.)  # no estate rows yet
    seed_estate(store, now)
    fed = perp_context_features(store, "BTC", now=now)
    assert fed[0] > 0          # cross-venue median 5m return positive
    assert fed[2] == 3 / 11    # 3 of 11 venues fresh
    assert fed[3] > 0          # median funding positive
    assert fed[5] > 0          # mark above oracle
    assert fed[6] > 0          # log10 OI centred
    full = full_context_features(store, market, ref, now=now)
    assert full[:13] == bare[:13] and full[13:] == fed


def test_full_context_challenger_learns_from_terminal_outcomes_only(tmp_path):
    now = datetime.now(UTC)
    store = SQLiteHotStore(tmp_path / "fullctx.sqlite")
    from parlay_bot.perpetuals.polymarket_research import PolymarketResearch
    PolymarketResearch(store).initialize()  # creates the outcomes table
    challenger = PolymarketFullContextChallenger(store)
    challenger.initialize()
    market, ref = current_inputs(now)
    assert challenger.observe(market, ref, now=now) is None  # below MIN_LABELS
    assert challenger.summary()["observed_contracts"] == 1
    assert challenger.summary()["learned_contracts"] == 0
    inputs = canonical(full_context_features(store, market, ref, now=now))
    with store.connect() as conn:
        for i in range(MIN_LABELS):
            expiry = now - timedelta(minutes=10 + i * 5)
            slug = f"fullctx-training-{i}"
            condition = f"0x{i + 1:064x}"
            conn.execute(
                """INSERT INTO rival_poly_fullctx_observations
                   (slug,condition_id,asset,horizon,resolution_source,
                    expires_at,observed_at,features_json,
                    evidence_sha256,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (slug, condition, "BTC", 5, market.resolution_source,
                 expiry.isoformat(), (expiry - timedelta(minutes=1)).isoformat(),
                 inputs, "b" * 64, "{}"),
            )
            conn.execute(
                """INSERT INTO rival_polymarket_ai_outcomes
                   (slug,condition_id,direction,resolved_at,
                    observed_at,receipt_sha256,receipt_json)
                   VALUES (?,?,?,?,?,?,?)""",
                (slug, condition, "UP" if i % 2 else "DOWN",
                 (expiry + timedelta(seconds=1)).isoformat(),
                 (expiry + timedelta(seconds=2)).isoformat(), "c" * 64, "{}"),
            )
    result = challenger.observe(market, ref, now=now)
    assert result is not None and result["research_only"] is True
    assert result["training_labels"] == MIN_LABELS
    summary = challenger.summary()
    assert summary["learned_contracts"] == MIN_LABELS
    assert summary["promoted"] is False
    with store.connect() as conn:
        state = conn.execute(
            "SELECT updates,weights_json FROM rival_poly_fullctx_weights"
        ).fetchone()
    assert state["updates"] == MIN_LABELS
    assert any(abs(w) > 0 for w in __import__("json").loads(state["weights_json"]))


def test_research_study_wires_full_context_challenger(tmp_path):
    from parlay_bot.perpetuals.polymarket_research import PolymarketResearch
    store = SQLiteHotStore(tmp_path / "fullctx.sqlite")
    live = PolymarketResearch(store)
    live.initialize()
    with store.connect() as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "rival_poly_fullctx_weights" in tables
    assert "rival_poly_fullctx_forward" in tables
