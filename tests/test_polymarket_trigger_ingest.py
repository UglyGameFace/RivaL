"""Slice S4 — signed issuance ingest: the Virginia watcher's records
are HMAC-verified at the bot host and land exactly once (record_id
seen-table over the tables' own (model, slug) dedupe), with bad
lines named, never silently dropped or double-applied."""
import json
from datetime import UTC, datetime

from parlay_bot.perpetuals.polymarket_trigger import (
    BASE_VARIANT,
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_ingest import (
    apply_signed_records,
    signed_line,
    summarize,
)
from parlay_bot.storage.hot import SQLiteHotStore

SECRET = "test-secret"
WS = 1_796_184_000


def _challenger(tmp_path):
    store = SQLiteHotStore(tmp_path / "ingest.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    return store, challenger


def _call_payload(**over):
    kwargs = {
        "slug": "btc-updown-15m-1796184000",
        "condition_id": "0x" + "ab" * 32,
        "resolution_source": "chainlink",
        "window_start": WS,
        "issued_at": datetime.fromtimestamp(WS + 130, UTC).isoformat(),
        "direction": "Up", "entry_price": 0.345, "mid_price": 0.345,
        "up_ask": 0.35, "down_ask": 0.66, "displacement": 0.001,
        "reference_price": 100.0, "spot_price": 100.1,
        "trigger_meta": {"feed": "ws", "origin": "virginia-watcher"},
        "model": BASE_VARIANT.model, "asset": "BTC",
        "window_seconds": 900,
    }
    kwargs.update(over)
    return {"kind": "call", "model": BASE_VARIANT.model,
            "slug": kwargs["slug"], "kwargs": kwargs}


def _rejection_payload(reason="no_trigger: max |disp| 0.01%"):
    return {"kind": "rejection", "model": BASE_VARIANT.model,
            "slug": "btc-updown-15m-1796184000",
            "kwargs": {
                "slug": "btc-updown-15m-1796184000", "window_start": WS,
                "recorded_at": datetime.fromtimestamp(
                    WS + 900, UTC).isoformat(),
                "direction": "Up", "reject_reason": reason,
                "mid_price": None,
                "trigger_meta": {"feed": "ws",
                                 "origin": "virginia-watcher"},
                "model": BASE_VARIANT.model}}


def test_signed_call_lands_and_replay_dedupes(tmp_path):
    store, challenger = _challenger(tmp_path)
    line = signed_line(SECRET, _call_payload())
    results = apply_signed_records([line], challenger, secret=SECRET)
    assert [r["status"] for r in results] == ["inserted"]
    assert challenger.summary()["calls"] == 1
    with store.connect() as conn:
        evidence = json.loads(conn.execute(
            "SELECT evidence_json FROM rival_poly_trigger_calls"
        ).fetchone()["evidence_json"])
    assert evidence["trigger"]["origin"] == "virginia-watcher"
    # The same line delivered again is a deduped no-op.
    results = apply_signed_records([line], challenger, secret=SECRET)
    assert [r["status"] for r in results] == ["duplicate"]
    assert challenger.summary()["calls"] == 1


def test_rejection_replay_dedupes_via_record_id(tmp_path):
    # record_rejection appends by design; exactly-once for replays
    # comes from the seen-table, so the same line twice = one row.
    store, challenger = _challenger(tmp_path)
    line = signed_line(SECRET, _rejection_payload(
        reason="skeptic_drift: moved"))
    first = apply_signed_records([line], challenger, secret=SECRET)
    second = apply_signed_records([line], challenger, secret=SECRET)
    assert [r["status"] for r in first] == ["inserted"]
    assert [r["status"] for r in second] == ["duplicate"]
    with store.connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM rival_poly_trigger_rejections"
        ).fetchone()["n"]
    assert n == 1


def test_bad_signature_and_tampered_record_id_are_named(tmp_path):
    _, challenger = _challenger(tmp_path)
    line = signed_line("wrong-secret", _call_payload())
    results = apply_signed_records([line], challenger, secret=SECRET)
    assert [r["status"] for r in results] == ["bad_signature"]
    assert challenger.summary()["calls"] == 0
    envelope = json.loads(signed_line(SECRET, _call_payload()))
    envelope["payload"]["kwargs"]["entry_price"] = 0.99  # tamper
    results = apply_signed_records(
        [json.dumps(envelope)], challenger, secret=SECRET)
    assert [r["status"] for r in results] == ["bad_record"]
    assert challenger.summary()["calls"] == 0
    results = apply_signed_records(["not json"], challenger,
                                   secret=SECRET)
    assert [r["status"] for r in results] == ["bad_record"]
    assert summarize(results) == {"bad_record": 1}


def test_batch_isolates_a_bad_line(tmp_path):
    _, challenger = _challenger(tmp_path)
    good = signed_line(SECRET, _call_payload())
    bad = signed_line("nope", _rejection_payload())
    results = apply_signed_records([bad, good], challenger,
                                   secret=SECRET)
    assert [r["status"] for r in results] == ["bad_signature",
                                              "inserted"]
    assert challenger.summary()["calls"] == 1
