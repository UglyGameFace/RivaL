"""Correction 2 (owner-adopted 2026-12-08) — the PROVING
presentation off-ramp and the named gate leg.

Two mechanisms on top of the S6 callmaker wiring:

- ``PolymarketComposedEngine.presentation_state`` is the single
  standing check both presentation surfaces consult: presentation
  is on only while the running mean net on the last 150 settled
  agreements is not negative, and it fails closed — fewer than 150
  settled, or an unreadable ledger, reads as off.
- The standing note names the gate leg the engine has not passed,
  derived from the summary's own fields (settled outcomes, then
  calibration, then after-cost net).

With the callmaker flag off, neither mechanism is consulted and
every surface behaves exactly as before.
"""
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from parlay_bot.discord_app.polymarket_live_board import (
    LivePolymarketBoardService,
    LivePolymarketBoardStore,
)
from parlay_bot.discord_app.polymarket_watch import PolymarketListedWindow
from parlay_bot.perpetuals.desk_feed import (
    apply_signed_desk_records,
    callmaker_gate,
)
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PRESENTATION_WINDOW,
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    MODEL as BASE_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_ingest import signed_line
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS0 = 1_796_184_000

# BTC 15m after the fee-schedule change: rate 0.05, so at entry 0.50
# the fee is 0.0125 — a win nets +48.75c and a loss -51.25c. At entry
# 0.02 the fee is ~0.00098 — a win nets ~+97.90c, a loss ~-2.10c.
WIN_NET = 48.75
LOSS_NET = -51.25


# ---- seeding ------------------------------------------------------------


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "offramp.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    return store, challenger, engine


def _seed_agree(store, challenger, engine, index, *, entry=0.50,
                won=True, resolved_offset_min=0):
    """One composed agree for its own window, settled as a win or a
    loss, with a settlement stamp ``resolved_offset_min`` minutes
    after the base stamp — the off-ramp orders by settlement time."""
    ws = WS0 + index * 900
    slug = f"btc-updown-15m-{ws}"
    issued = datetime.fromtimestamp(ws + 181, UTC)
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=ws,
        issued_at=issued, direction="Up", entry_price=entry,
        mid_price=entry - 0.005, up_ask=entry, down_ask=1 - entry,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=BASE_MODEL, asset="BTC",
        window_seconds=900)
    assert inserted
    evidence = canonical({"slug": slug, "state": "ok"})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,
                resolution_source,recorded_at,trigger_direction,
                entry_price,learner_model,learner_state,state_detail,
                probability_up,learner_direction,weights_sha256,
                weights_updates,features_json,evidence_sha256,
                evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (BASE_MODEL, slug, f"cond-{slug}", "BTC", 15,
             "polymarket", issued.isoformat(), "UP", entry,
             "polymarket-fullcontext-logistic-v1", "ok",
             None, 0.99, "UP", "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )
    assert engine.compose_for_slug(slug) == "agree"
    resolved = datetime.fromtimestamp(WS0, UTC) + timedelta(
        minutes=resolved_offset_min)
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, f"cond-{slug}", "UP" if won else "DOWN",
             resolved.isoformat(), resolved.isoformat(),
             "cd" * 32, "{}"),
        )
    return slug


def _seed_batch(store, challenger, engine, start, count, **kwargs):
    for i in range(count):
        _seed_agree(store, challenger, engine, start + i,
                    resolved_offset_min=start + i, **kwargs)


def _fresh_state(engine):
    engine._presentation_cache = None
    return engine.presentation_state()


# ---- the guard's math -----------------------------------------------------


def test_guard_window_is_exactly_the_last_150_settled(tmp_path):
    store, challenger, engine = _store(tmp_path)
    # The 10 oldest settlements are cheap losses; the last 150 are
    # wins. The window must see only the wins.
    _seed_batch(store, challenger, engine, 0, 10,
                entry=0.02, won=False)
    _seed_batch(store, challenger, engine, 10, 150, won=True)
    state = _fresh_state(engine)
    assert state["on"] is True
    assert state["reason"] == "ok"
    assert state["settled_agrees"] == 160
    assert state["window_settled"] == PRESENTATION_WINDOW
    assert state["window_mean_net_cents"] == pytest.approx(WIN_NET)


def test_guard_window_ignores_a_positive_overall_mean(tmp_path):
    store, challenger, engine = _store(tmp_path)
    # The 10 oldest settlements are near-full-payout wins at a cheap
    # entry, so the all-time mean is positive — but the last 150
    # settled are cheap losses, so the window mean is negative and
    # presentation is off.
    _seed_batch(store, challenger, engine, 0, 10,
                entry=0.02, won=True)
    _seed_batch(store, challenger, engine, 10, 150,
                entry=0.02, won=False)
    standing = engine.standing()
    assert standing["agreed_mean_net_cents"] > 0
    state = _fresh_state(engine)
    assert state["on"] is False
    assert state["reason"] == "negative_window_mean"
    assert state["window_settled"] == PRESENTATION_WINDOW
    assert state["window_mean_net_cents"] == pytest.approx(-2.098)


def test_guard_sign_boundary_at_the_window_mean(tmp_path):
    # At entry 0.50 a win nets +48.75c and a loss -51.25c, so the
    # window mean crosses zero between 76 and 77 wins in 150.
    store, challenger, engine = _store(tmp_path)
    _seed_batch(store, challenger, engine, 0, 76, won=True)
    _seed_batch(store, challenger, engine, 76, 74, won=False)
    state = _fresh_state(engine)
    expected = (76 * WIN_NET + 74 * LOSS_NET) / 150
    assert expected < 0
    assert state["window_mean_net_cents"] == pytest.approx(expected)
    assert state["on"] is False
    assert state["reason"] == "negative_window_mean"

    store, challenger, engine = _store(tmp_path / "b")
    _seed_batch(store, challenger, engine, 0, 77, won=True)
    _seed_batch(store, challenger, engine, 77, 73, won=False)
    state = _fresh_state(engine)
    expected = (77 * WIN_NET + 73 * LOSS_NET) / 150
    assert expected > 0
    assert state["window_mean_net_cents"] == pytest.approx(expected)
    assert state["on"] is True
    assert state["reason"] == "ok"


def test_guard_fails_closed_below_150_settled(tmp_path):
    store, challenger, engine = _store(tmp_path)
    _seed_batch(store, challenger, engine, 0, 149, won=True)
    state = _fresh_state(engine)
    assert state["on"] is False
    assert state["reason"] == "insufficient_settled"
    assert state["settled_agrees"] == 149
    assert state["window_settled"] == 149
    assert state["window_mean_net_cents"] == pytest.approx(WIN_NET)


def test_guard_fails_closed_when_the_ledger_is_unreadable(tmp_path):
    store, challenger, engine = _store(tmp_path)
    _seed_batch(store, challenger, engine, 0, 3, won=True)
    with store.connect() as conn:
        conn.execute("DROP TABLE rival_polymarket_ai_outcomes")
    state = _fresh_state(engine)
    assert state["on"] is False
    assert state["reason"] == "unavailable"
    assert state["window_mean_net_cents"] is None


def test_guard_logs_each_transition_once(tmp_path, caplog):
    store, challenger, engine = _store(tmp_path)
    # First read: off (nothing settled) — an initial state, not a
    # transition, so nothing is logged yet.
    with caplog.at_level(logging.INFO):
        assert _fresh_state(engine)["on"] is False
        assert "presentation" not in caplog.text
        _seed_batch(store, challenger, engine, 0, 150, won=True)
        assert _fresh_state(engine)["on"] is True
        assert "PROVING presentation resumed" in caplog.text
        caplog.clear()
        # A cached re-read is not a transition and logs nothing.
        assert engine.presentation_state()["on"] is True
        assert caplog.text == ""
        _seed_batch(store, challenger, engine, 150, 150, won=False)
        assert _fresh_state(engine)["on"] is False
        assert "PROVING presentation ended" in caplog.text
        assert "negative_window_mean" in caplog.text


# ---- the standing note ----------------------------------------------------


def test_note_names_the_calibration_leg(tmp_path):
    store, challenger, engine = _store(tmp_path)
    # 100 wins / 50 losses at entry 0.50: count and money legs pass
    # (mean net +15.42c), but the engine's hard-call Brier (1/3)
    # trails the market baseline's (~0.252), so the calibration leg
    # is the unpassed one and the note must name it.
    _seed_batch(store, challenger, engine, 0, 100, won=True)
    _seed_batch(store, challenger, engine, 100, 50, won=False)
    standing = engine.standing()
    assert standing["unpassed_leg"] == "calibration"
    note = engine.proving_note()
    assert "150 settled calls" in note
    assert "+15.42¢" in note
    assert "mean net after fees" in note
    assert "calibration" in note
    assert "has not passed" in note


def test_note_names_the_settled_outcomes_leg_below_the_floor(tmp_path):
    store, challenger, engine = _store(tmp_path)
    _seed_batch(store, challenger, engine, 0, 3, won=True)
    standing = engine.standing()
    assert standing["unpassed_leg"] == "settled outcomes"
    note = engine.proving_note()
    assert "3 settled calls" in note
    assert "settled outcomes" in note


# ---- both presentation sites honor the guard -------------------------------


class _GuardedFakeEngine:
    """The S6 fake engine plus a presentation state."""

    def __init__(self, found, *, on=True):
        self.found = found
        self.on = on
        self.seen = None

    def decision_for_window(self, *, asset, horizon, window_start):
        self.seen = (asset, horizon, window_start)
        return self.found

    def proving_note(self):
        return "PROVING-LINE"

    def presentation_state(self):
        return {"on": self.on, "reason": "ok" if self.on
                else "negative_window_mean"}


def _relay_call(**overrides):
    call = {
        "call_id": "btc-15m-live-1", "lane": "btc-15m-live",
        "asset": "BTC", "window_start": WS0, "window_end": WS0 + 900,
        "direction": "Up", "entry_price": 0.77, "replay": 0,
        "payload": json.dumps(
            {"trigger": {"elapsed_at_trigger_s": 130}}),
    }
    call.update(overrides)
    return call


def test_callmaker_gate_honors_the_off_ramp():
    call = _relay_call()
    engine = _GuardedFakeEngine({"decision": "agree"}, on=False)
    assert callmaker_gate(engine, call) == ("skip", None)
    engine = _GuardedFakeEngine({"decision": "agree"}, on=True)
    assert callmaker_gate(engine, call) == ("send", "PROVING-LINE")


def test_callmaker_gate_real_engine_off_ramp_blocks_an_agree(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _seed_agree(store, challenger, engine, 0, won=False,
                       resolved_offset_min=0)
    _seed_batch(store, challenger, engine, 1, 149, won=False)
    # The engine's decision for the seeded window IS an agree — the
    # off-ramp alone turns the gate to skip.
    found = engine.decision_for_window(
        asset="BTC", horizon=15, window_start=WS0)
    assert found["decision"] == "agree"
    assert found["slug"] == slug
    assert callmaker_gate(engine, _relay_call()) == ("skip", None)


def _board_setup(tmp_path, *, callmaker=False):
    hot = SQLiteHotStore(tmp_path / "live_board.sqlite")
    hot.initialize()
    store = LivePolymarketBoardStore(hot)
    store.initialize()
    channel = SimpleNamespace(
        id=555,
        send=AsyncMock(return_value=SimpleNamespace(id=901)),
        get_partial_message=lambda _id: SimpleNamespace(
            edit=AsyncMock()),
    )
    bot = SimpleNamespace(get_partial_messageable=lambda _id: channel)
    service = LivePolymarketBoardService(
        bot=bot, store=store, reader=SimpleNamespace(), market=None,
        callmaker=callmaker,
    )
    return hot, store, service, channel


def _window(now):
    start = datetime.fromtimestamp(int(now.timestamp()) // 300 * 300, UTC)
    return PolymarketListedWindow(
        asset="BTC", horizon=5,
        slug=f"btc-updown-5m-{int(start.timestamp())}",
        opens=start, closes=start + timedelta(minutes=5),
        accepting_orders=True, price_to_beat=None,
    )


def _land_relay_call(service, current):
    ws = int(current.opens.timestamp())
    payload = {
        "kind": "desk_call",
        "call_id": f"btc-5m-live2-{ws}-down",
        "lane": "btc-5m-live2", "asset": "BTC",
        "window_start": ws, "window_end": ws + 300,
        "direction": "Down", "entry_price": 0.76, "mid_price": 0.755,
        "fired_at": "2026-12-05T00:55:57-05:00",
        "trigger": {"elapsed_at_trigger_s": 58,
                    "displacement_pct": 0.1366, "feed": "ws"},
        "replay": False,
    }
    key = "offramp-test-" + "key"
    result = apply_signed_desk_records(
        [signed_line(key, payload)], service.desk_relay,
        **{'secret': key})  # noqa: PIE804
    assert [r["status"] for r in result] == ["inserted"]


@pytest.mark.asyncio
async def test_panel_honors_the_off_ramp(tmp_path):
    hot, _store_obj, service, _channel = _board_setup(
        tmp_path, callmaker=True)
    try:
        current = _window(datetime.now(UTC))
        _land_relay_call(service, current)
        decided = datetime.now(UTC).isoformat()
        # Presentation off: even an agree headlines nothing.
        service.composed_engine = _GuardedFakeEngine(
            {"decision": "agree", "decided_at": decided}, on=False)
        assert await service._desk_call(current, "BTC", 5) is None
        # Presentation on: the agree headlines with the note.
        service.composed_engine = _GuardedFakeEngine(
            {"decision": "agree", "decided_at": decided}, on=True)
        call = await service._desk_call(current, "BTC", 5)
        assert call is not None
        assert call.proving_note == "PROVING-LINE"
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_panel_flag_off_never_consults_the_guard(tmp_path):
    hot, _store_obj, service, _channel = _board_setup(
        tmp_path, callmaker=False)
    try:
        current = _window(datetime.now(UTC))
        _land_relay_call(service, current)

        class _ExplodingEngine:
            def presentation_state(self):
                raise AssertionError(
                    "the guard must not be consulted with the flag off")

            def decision_for_window(self, **_kwargs):
                raise AssertionError(
                    "the gate must not be consulted with the flag off")

        service.composed_engine = _ExplodingEngine()
        call = await service._desk_call(current, "BTC", 5)
        assert call is not None
        assert call.label == "Desk Live 2 · 5-minute banded trigger"
        assert call.proving_note is None
    finally:
        hot.close()
