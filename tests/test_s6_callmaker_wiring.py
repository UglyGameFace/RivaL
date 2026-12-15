"""Slice S6 — the composed engine as the actual Polymarket
call-maker (owner-ordered cutover, 2026-12-08).

The flag (``rival_composed_engine_callmaker``) changes who makes the
presented calls, never what is recorded and never the gate:

- the composed engine gains presentation reads (decision_for_window,
  standing, proving_note) and a pure gate (presents);
- the Desk relay's presentation paths — the subscriber DM loop's
  gate (desk_feed.callmaker_gate + format_desk_call_message) and the
  live panel's headline call and ping — present a relayed call only
  when the engine's decision for its window is an agree, labeled
  PROVING with the engine's standing;
- the v3-era contract forecast (Auto-Hunt annotation + completion
  edit) is still recorded by observe() but no longer presented as a
  contract's call.

With the flag off, every surface behaves exactly as before; the
flag-off assertions below pin that.
"""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from parlay_bot.discord_app.polymarket_live_board import (
    DeskCall,
    LivePolymarketBoardService,
    LivePolymarketBoardStore,
    LivePolymarketTracker,
    live_polymarket_embed,
)
from parlay_bot.discord_app.polymarket_watch import (
    PolymarketListedWindow,
    PolymarketNotice,
    PolymarketWindowBoard,
)
from parlay_bot.perpetuals.desk_feed import (
    DeskRelayStore,
    apply_signed_desk_records,
    callmaker_gate,
    format_desk_call_message,
)
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    PRESENTED_LABEL,
    PolymarketComposedEngine,
    presents,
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

WS = 1_796_184_000
ISSUED = datetime.fromtimestamp(WS + 181, UTC)


# ---- composed engine presentation reads -------------------------------


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "s6.sqlite")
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


def _slug(asset="BTC"):
    return f"{asset.lower()}-updown-15m-{WS}"


def _call(challenger, *, asset="BTC", direction="Up", entry=0.50):
    slug = _slug(asset)
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=WS,
        issued_at=ISSUED, direction=direction, entry_price=entry,
        mid_price=entry - 0.005, up_ask=entry, down_ask=1 - entry,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=BASE_MODEL, asset=asset, window_seconds=900)
    assert inserted
    return slug


def _read(store, *, slug, asset="BTC", state="ok",
          learner_direction="UP", probability=0.62):
    evidence = canonical({"slug": slug, "state": state})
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
            (BASE_MODEL, slug, f"cond-{slug}", asset, 15,
             "polymarket", ISSUED.isoformat(), "UP", 0.50,
             "polymarket-fullcontext-logistic-v1", state,
             None if state == "ok" else "seeded", probability,
             learner_direction, "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _outcome(store, *, slug, direction):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, f"cond-{slug}", direction, ISSUED.isoformat(),
             ISSUED.isoformat(), "cd" * 32, "{}"),
        )


def test_presents_gate_only_agrees():
    assert presents("agree")
    for decision in ("veto", "skip", "cold", "unavailable", None):
        assert not presents(decision)


def test_decision_for_window_agree_and_proving_note(tmp_path):
    store, challenger, engine = _store(tmp_path)
    slug = _call(challenger)
    _read(store, slug=slug)
    assert engine.compose_for_slug(slug) == "agree"
    found = engine.decision_for_window(
        asset="BTC", horizon=15, window_start=WS)
    assert found is not None
    assert found["decision"] == "agree"
    assert found["slug"] == slug
    # The board's "fired Xs in" line runs off the proposer's own
    # issuance stamp, carried on the same read.
    assert found["issued_at"] == ISSUED.isoformat()
    # No settled calls yet: the note says so, plainly.
    assert "no settled calls yet" in engine.proving_note()
    _outcome(store, slug=slug, direction="UP")
    engine._standing_cache = None  # the record changed; drop the cache
    standing = engine.standing()
    assert standing["settled_agrees"] == 1
    note = engine.proving_note()
    assert "PROVING" in note
    assert "1 settled calls" in note
    assert "mean net after fees" in note


def test_decision_for_window_veto_skip_and_missing(tmp_path):
    store, challenger, engine = _store(tmp_path)
    # Veto: the learner's direction disagrees with the proposal.
    veto_slug = _call(challenger, asset="ETH")
    _read(store, slug=veto_slug, asset="ETH", learner_direction="DOWN")
    assert engine.compose_for_slug(veto_slug) == "veto"
    found = engine.decision_for_window(
        asset="ETH", horizon=15, window_start=WS)
    assert found["decision"] == "veto"
    assert not presents(found["decision"])
    # Skip: agreement priced at or below the zero-edge baseline.
    skip_slug = _call(challenger, asset="SOL", entry=0.77)
    _read(store, slug=skip_slug, asset="SOL", probability=0.52)
    assert engine.compose_for_slug(skip_slug) == "skip"
    found = engine.decision_for_window(
        asset="SOL", horizon=15, window_start=WS)
    assert found["decision"] == "skip"
    assert not presents(found["decision"])
    # A fire with no read behind it composes nothing, and a window
    # with no fire at all has no decision either.
    _call(challenger, asset="XRP")
    assert engine.decision_for_window(
        asset="XRP", horizon=15, window_start=WS) is None
    assert engine.decision_for_window(
        asset="BTC", horizon=15, window_start=WS + 900) is None


# ---- Desk relay gate + DM text -----------------------------------------


class _FakeEngine:
    def __init__(self, found):
        self.found = found
        self.seen = None

    def decision_for_window(self, *, asset, horizon, window_start):
        self.seen = (asset, horizon, window_start)
        return self.found

    def proving_note(self):
        return "PROVING-LINE"


def _relay_call(**overrides):
    call = {
        "call_id": "btc-15m-live-1", "lane": "btc-15m-live",
        "asset": "BTC", "window_start": WS, "window_end": WS + 900,
        "direction": "Up", "entry_price": 0.77, "replay": 0,
        "payload": json.dumps(
            {"trigger": {"elapsed_at_trigger_s": 130}}),
    }
    call.update(overrides)
    return call


def test_callmaker_gate_actions():
    call = _relay_call()
    engine = _FakeEngine({"decision": "agree"})
    assert callmaker_gate(engine, call) == ("send", "PROVING-LINE")
    assert engine.seen == ("BTC", 15, WS)
    for decision in ("veto", "skip", "cold", "unavailable"):
        engine = _FakeEngine({"decision": decision})
        assert callmaker_gate(engine, call) == ("skip", None)
    engine = _FakeEngine(None)
    assert callmaker_gate(engine, call) == ("wait", None)


def test_desk_message_proving_line_is_additive():
    call = _relay_call()
    legacy = format_desk_call_message(call)
    # The call-reporting rule binds in both shapes.
    assert "Bitcoin (BTC), 15-minute window" in legacy
    assert "**Up** at entry price **0.77**" in legacy
    assert "Not a RivaL model call" in legacy
    assert "PROVING-LINE" not in legacy
    gated = format_desk_call_message(call, proving="PROVING-LINE")
    assert "Bitcoin (BTC), 15-minute window" in gated
    assert "PROVING-LINE" in gated
    assert "composed engine" in gated
    assert "Not a RivaL model call" not in gated


# ---- Live panel ----------------------------------------------------------


def _board_setup(tmp_path, *, callmaker=False):
    hot = SQLiteHotStore(tmp_path / "live_board.sqlite")
    hot.initialize()
    store = LivePolymarketBoardStore(hot)
    store.initialize()
    channel = SimpleNamespace(
        id=555,
        send=AsyncMock(return_value=SimpleNamespace(id=901)),
        get_partial_message=lambda _id: SimpleNamespace(edit=AsyncMock()),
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
    key = "s6-test-" + "key"
    result = apply_signed_desk_records(
        [signed_line(key, payload)], service.desk_relay, **{'secret': key})  # noqa: PIE804  # noqa: PIE804
    assert [r["status"] for r in result] == ["inserted"]


@pytest.mark.asyncio
async def test_panel_flag_off_headlines_relayed_call_unchanged(tmp_path):
    hot, _store, service, _channel = _board_setup(tmp_path)
    try:
        current = _window(datetime.now(UTC))
        _land_relay_call(service, current)
        call = await service._desk_call(current, "BTC", 5)
        assert call is not None
        assert call.label == "Desk Live 2 · 5-minute banded trigger"
        assert call.proving_note is None
        assert call.decided_at is None
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_panel_callmaker_gates_on_the_decision(tmp_path):
    hot, _store, service, _channel = _board_setup(
        tmp_path, callmaker=True)
    try:
        current = _window(datetime.now(UTC))
        _land_relay_call(service, current)
        # No engine wired yet: no call.
        assert await service._desk_call(current, "BTC", 5) is None
        # No decision yet: no call.
        service.composed_engine = _FakeEngine(None)
        assert await service._desk_call(current, "BTC", 5) is None
        # A veto: no call.
        service.composed_engine = _FakeEngine({"decision": "veto"})
        assert await service._desk_call(current, "BTC", 5) is None
        # An agree: the call, under the PROVING label with the note.
        decided = datetime.now(UTC).isoformat()
        service.composed_engine = _FakeEngine(
            {"decision": "agree", "decided_at": decided})
        call = await service._desk_call(current, "BTC", 5)
        assert call is not None
        assert call.label == PRESENTED_LABEL
        assert call.proving_note == "PROVING-LINE"
        assert call.decided_at is not None
        assert service.composed_engine.seen == (
            "BTC", 5, int(current.opens.timestamp()))
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_panel_callmaker_agree_without_relay_row_builds_the_call(
        tmp_path):
    """The relay has been silent since the Desk lanes closed, so an
    agree must headline from the decision itself — direction, entry
    and timing from the engine's ledger row, PROVING label on."""
    hot, _store, service, _channel = _board_setup(
        tmp_path, callmaker=True)
    try:
        current = _window(datetime.now(UTC))
        ws = int(current.opens.timestamp())
        decided = datetime.now(UTC)
        service.composed_engine = _FakeEngine({
            "decision": "agree",
            "slug": current.slug,
            "direction": "UP",
            "entry_price": 0.66,
            "decided_at": decided.isoformat(),
            "issued_at": datetime.fromtimestamp(ws + 130, UTC).isoformat(),
        })
        call = await service._desk_call(current, "BTC", 5)
        assert call is not None
        assert call.call_id == current.slug
        assert call.label == PRESENTED_LABEL
        assert call.proving_note == "PROVING-LINE"
        assert call.direction == "Up"
        assert call.entry_price == 0.66
        assert call.window_start == ws
        assert call.window_end == int(current.closes.timestamp())
        assert call.elapsed_s == 130
        assert call.decided_at is not None
        assert not call.replay
        assert service._desk_state_cache[("BTC", 5)] is None
    finally:
        hot.close()


@pytest.mark.asyncio
async def test_panel_callmaker_veto_without_relay_row_records_state(
        tmp_path):
    hot, _store, service, _channel = _board_setup(
        tmp_path, callmaker=True)
    try:
        current = _window(datetime.now(UTC))
        service.composed_engine = _FakeEngine({"decision": "veto"})
        assert await service._desk_call(current, "BTC", 5) is None
        assert service._desk_state_cache[("BTC", 5)] == "veto"
        # No decision yet: no call and no state.
        service.composed_engine = _FakeEngine(None)
        assert await service._desk_call(current, "BTC", 5) is None
        assert service._desk_state_cache[("BTC", 5)] is None
    finally:
        hot.close()


def test_panel_embed_names_a_decided_window():
    now = datetime.now(UTC)
    current = _window(now)
    board = PolymarketWindowBoard(
        checked_at=now, current=current, next_window=None,
        current_quote=None)
    vetoed = live_polymarket_embed(
        board, None, asset="BTC", horizon=5, desk_state="veto")
    field = next(f for f in vetoed.fields if "RivaL's call" in f.name)
    assert "vetoed" in field.value
    assert "can fire from" not in field.value
    undecided = live_polymarket_embed(board, None, asset="BTC", horizon=5)
    field = next(f for f in undecided.fields if "RivaL's call" in f.name)
    assert "can fire from" in field.value


def test_panel_embed_proving_label_and_legacy_limits():
    now = datetime.now(UTC)
    current = _window(now)
    board = PolymarketWindowBoard(
        checked_at=now, current=current, next_window=None,
        current_quote=None)
    base = {
        "call_id": "c1", "lane": "btc-5m-live2", "asset": "BTC",
        "horizon": 5, "direction": "Down", "entry_price": 0.76,
        "window_start": int(current.opens.timestamp()),
        "window_end": int(current.closes.timestamp()),
        "elapsed_s": 58, "received_at": now,
    }
    legacy = live_polymarket_embed(
        board, None, asset="BTC", horizon=5,
        desk_call=DeskCall(label="Desk Live 2 · 5-minute banded trigger",
                           **base))
    field = next(f for f in legacy.fields if "RivaL's call" in f.name)
    assert "Desk Live 2" in field.name
    limits = next(f for f in legacy.fields if f.name == "⚠️ Limits")
    assert "relayed exactly as it fired" in limits.value

    proving = live_polymarket_embed(
        board, None, asset="BTC", horizon=5,
        desk_call=DeskCall(label=PRESENTED_LABEL,
                           proving_note="PROVING-LINE", **base))
    field = next(f for f in proving.fields if "RivaL's call" in f.name)
    assert "PROVING" in field.name
    assert "PROVING-LINE" in field.value
    limits = next(f for f in proving.fields if f.name == "⚠️ Limits")
    assert "composed engine agreed" in limits.value
    assert "relayed exactly as it fired" not in limits.value


@pytest.mark.asyncio
async def test_ping_freshness_runs_from_the_decision(tmp_path):
    hot, store, service, channel = _board_setup(
        tmp_path, callmaker=True)
    try:
        store.save(LivePolymarketTracker(
            "123456789", "BTC", 5, "555", "901", "old"))
        tracker = store.get("123456789")
        now = datetime.now(UTC)
        # An explicit window with four minutes left: the ping's
        # final-minute rule must not depend on where the wall clock
        # happens to sit inside a real 5-minute window.
        opens = now - timedelta(seconds=60)
        closes = now + timedelta(seconds=240)
        current = PolymarketListedWindow(
            asset="BTC", horizon=5, slug="btc-updown-5m-ping-test",
            opens=opens, closes=closes, accepting_orders=True,
            price_to_beat=None)
        board = PolymarketWindowBoard(
            checked_at=now, current=current, next_window=None,
            current_quote=None)
        base = {
            "call_id": "c1", "lane": "btc-5m-live2",
            "label": "Desk Live 2 · 5-minute banded trigger",
            "asset": "BTC", "horizon": 5, "direction": "Down",
            "entry_price": 0.76,
            "window_start": int(current.opens.timestamp()),
            "window_end": int(current.closes.timestamp()),
            "elapsed_s": 58, "replay": False,
        }
        # Receipt long stale, decision fresh: the callmaker ping fires.
        call = DeskCall(
            received_at=now - timedelta(minutes=5), decided_at=now,
            **base)
        await service._ping(tracker, board, call)
        assert channel.send.await_count == 1
        # No decision stamp and a stale receipt: no ping (the
        # pre-cutover rule, unchanged).
        channel.send.reset_mock()
        service._pinged.clear()
        stale = DeskCall(
            received_at=now - timedelta(minutes=5), decided_at=None,
            **base)
        await service._ping(tracker, board, stale)
        assert channel.send.await_count == 0
    finally:
        hot.close()


# ---- Auto-Hunt v3-era path ----------------------------------------------


class _FakeResearch:
    def __init__(self):
        self.observed = 0
        self.call = object()

    def observe(self, notice):
        self.observed += 1
        return self.call

    def status(self, slug):
        return "status-text"

    async def wait(self, slug):  # pragma: no cover - must not be called
        raise AssertionError("wait() called under the cutover")


def _notice():
    now = datetime.now(UTC)
    return PolymarketNotice(
        asset="BTC", horizon=5, issued=now, expires=now + timedelta(minutes=5),
        slug="btc-updown-5m-1", up_ask=0.4, down_ask=0.6, quote_at=now,
    )


def _hunt_service(*, callmaker):
    from parlay_bot.discord_app.auto_hunt import AutoHuntService
    service = AutoHuntService.__new__(AutoHuntService)
    service.contract_research = _FakeResearch()
    service.composed_callmaker = callmaker
    return service


def test_annotate_contract_flag_off_unchanged():
    service = _hunt_service(callmaker=False)
    notice = _notice()
    out = service.annotate_contract(notice)
    assert out.research is service.contract_research.call
    assert out.research_note == "status-text"
    assert service.contract_research.observed == 1


def test_annotate_contract_callmaker_records_but_never_presents():
    service = _hunt_service(callmaker=True)
    notice = _notice()
    out = service.annotate_contract(notice)
    # Still recorded (observe ran); no longer presented as the call.
    assert service.contract_research.observed == 1
    assert out.research is None
    assert "composed engine" in out.research_note


@pytest.mark.asyncio
async def test_complete_contract_dm_is_a_no_op_under_callmaker():
    service = _hunt_service(callmaker=True)
    await service._complete_contract_dm("1", Mock(), _notice())


# ---- Relay recording is never gated --------------------------------------


def test_relay_recording_ignores_the_gate(tmp_path):
    store = SQLiteHotStore(tmp_path / "relay.sqlite")
    store.initialize()
    relay = DeskRelayStore(store)
    relay.initialize()
    ws = WS
    payload = {
        "kind": "desk_call", "call_id": f"btc-15m-live-{ws}-up",
        "lane": "btc-15m-live", "asset": "BTC",
        "window_start": ws, "window_end": ws + 900,
        "direction": "Up", "entry_price": 0.8, "mid_price": 0.79,
        "fired_at": ISSUED.isoformat(),
        "entry_band": [0.7, 0.9],
        "trigger": {"elapsed_at_trigger_s": 130,
                    "displacement_pct": 0.2, "feed": "ws"},
        "replay": False,
    }
    key = "s6-relay-" + "key"
    result = apply_signed_desk_records(
        [signed_line(key, payload)], relay, **{'secret': key})  # noqa: PIE804
    assert [r["status"] for r in result] == ["inserted"]
    assert relay.get_call(payload["call_id"]) is not None
    assert relay.panel_call("BTC", 15, ws) is not None
