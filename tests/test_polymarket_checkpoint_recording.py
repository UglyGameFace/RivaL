"""BTC 60m +1800s checkpoint recording: selection, idempotency, fees.

The observations table keeps only the first (~41 s) book snapshot per
contract; the checkpoint table is the EVT tail test's later data path.
These tests pin the recording rule without any network: notices are
constructed directly, exactly as the reader builds them.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from parlay_bot.discord_app import polymarket_watch as poly
from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_learning import (
    CHECKPOINT_SECONDS,
    PolymarketOutcomeLearner,
    book_features,
    checkpoint_status,
)
from parlay_bot.storage.hot import SQLiteHotStore

CONDITION = "0x" + "b" * 64
OPEN = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)

FEE_EVIDENCE = {
    "slug": "fixture", "condition_id": CONDITION,
    "fees_enabled": True,
    "fee_schedule": {"rate": 0.01, "exponent": 1},
    "fee_rate": 0.01,
    "receipt_sha256": "f" * 64,
    "cost_status": "gamma_fee_and_depth_paper_only",
    "actual_fills_proven": False,
}


def checkpoint_notice(offset_seconds=1830, **overrides):
    quote_at = OPEN + timedelta(seconds=offset_seconds)
    notice = poly.PolymarketNotice(
        asset="BTC", horizon=60,
        slug=poly.market_slug("BTC", 60, OPEN),
        issued=OPEN, expires=OPEN + timedelta(minutes=60),
        quote_at=quote_at, received_at=quote_at,
        up_ask=.30, down_ask=.72,
        up_average_ask=.31, down_average_ask=.73,
        condition_id=CONDITION, up_token_id="1" * 60, down_token_id="2" * 60,
        resolution_source="https://data.chain.link/streams/btc-usd-twap-60s-streams",
        fee_rate=0.01, fee_evidence=dict(FEE_EVIDENCE),
    )
    return replace(notice, **overrides) if overrides else notice


def learner(tmp_path):
    store = SQLiteHotStore(tmp_path / "checkpoint.sqlite")
    outcome = PolymarketOutcomeLearner(store)
    outcome.initialize()
    return store, outcome


def checkpoint_rows(store):
    with store.connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM rival_polymarket_checkpoints").fetchall()]


def test_checkpoint_records_at_1800_with_fee_evidence(tmp_path):
    store, outcome = learner(tmp_path)
    notice = checkpoint_notice(1830)
    assert checkpoint_status(notice) == "due"
    assert outcome.observe_checkpoint(notice, now=notice.quote_at) == "recorded"
    rows = checkpoint_rows(store)
    assert len(rows) == 1
    row = rows[0]
    assert row["slug"] == notice.slug
    assert row["checkpoint_seconds"] == CHECKPOINT_SECONDS == 1800
    assert row["offset_seconds"] == 1830
    assert row["asset"] == "BTC" and row["horizon"] == 60
    assert row["features_json"] == canonical(book_features(notice))
    # Fee evidence is the market's own, stored beside the snapshot.
    assert row["fee_rate"] == 0.01
    assert json.loads(row["fee_schedule_json"]) == {"rate": 0.01, "exponent": 1}
    assert json.loads(row["fee_evidence_json"])["receipt_sha256"] == "f" * 64
    evidence = json.loads(row["evidence_json"])
    assert evidence["checkpoint_seconds"] == 1800
    assert evidence["offset_seconds"] == 1830
    assert evidence["fee_rate"] == 0.01
    store.close()


def test_checkpoint_not_due_at_the_early_snapshot(tmp_path):
    store, outcome = learner(tmp_path)
    # The existing early snapshot lands ~41 s in; 1799 s is still not due.
    for offset in (41, 900, 1799):
        notice = checkpoint_notice(offset)
        assert checkpoint_status(notice) == "not_due"
        assert outcome.observe_checkpoint(notice, now=notice.quote_at) == "not_due"
    assert checkpoint_rows(store) == []
    store.close()


def test_checkpoint_window_passed_beyond_tolerance(tmp_path):
    store, outcome = learner(tmp_path)
    late = checkpoint_notice(2400)
    assert checkpoint_status(late) == "window_passed"
    assert outcome.observe_checkpoint(late, now=late.quote_at) == "window_passed"
    assert checkpoint_rows(store) == []
    edge = checkpoint_notice(2399)
    assert outcome.observe_checkpoint(edge, now=edge.quote_at) == "recorded"
    assert len(checkpoint_rows(store)) == 1
    store.close()


def test_checkpoint_idempotent_first_notice_wins(tmp_path):
    store, outcome = learner(tmp_path)
    first = checkpoint_notice(1830)
    assert outcome.observe_checkpoint(first, now=first.quote_at) == "recorded"
    # A retry/restart with a moved book must not duplicate or overwrite.
    moved = checkpoint_notice(1900, up_ask=.20, down_ask=.82,
                              up_average_ask=.21, down_average_ask=.83)
    assert outcome.observe_checkpoint(moved, now=moved.quote_at) == "already_recorded"
    rows = checkpoint_rows(store)
    assert len(rows) == 1
    assert rows[0]["offset_seconds"] == 1830
    assert rows[0]["features_json"] == canonical(book_features(first))
    store.close()


def test_checkpoint_missing_fee_evidence_fails_closed(tmp_path):
    store, outcome = learner(tmp_path)
    cases = (
        checkpoint_notice(1830, fee_rate=None),
        checkpoint_notice(1830, fee_evidence=None),
        checkpoint_notice(1830, fee_evidence={
            **FEE_EVIDENCE, "fee_schedule": None}),
        checkpoint_notice(1830, fee_evidence={
            k: v for k, v in FEE_EVIDENCE.items() if k != "receipt_sha256"}),
    )
    for notice in cases:
        assert outcome.observe_checkpoint(notice, now=notice.quote_at) \
            == "missing_fee_evidence"
    assert checkpoint_rows(store) == []
    store.close()


def test_checkpoint_fee_free_market_is_complete_evidence(tmp_path):
    store, outcome = learner(tmp_path)
    evidence = {**FEE_EVIDENCE, "fees_enabled": False,
                "fee_schedule": None, "fee_rate": 0.0}
    notice = checkpoint_notice(1830, fee_rate=0.0, fee_evidence=evidence)
    assert outcome.observe_checkpoint(notice, now=notice.quote_at) == "recorded"
    row = checkpoint_rows(store)[0]
    assert row["fee_rate"] == 0.0
    assert row["fee_schedule_json"] is None
    store.close()


def test_checkpoint_scope_is_btc_60m_only(tmp_path):
    store, outcome = learner(tmp_path)
    for notice in (checkpoint_notice(1830, asset="ETH"),
                   checkpoint_notice(1830, horizon=15),
                   checkpoint_notice(1830, horizon=5)):
        assert checkpoint_status(notice) == "out_of_scope"
        assert outcome.observe_checkpoint(notice, now=notice.quote_at) \
            == "out_of_scope"
    assert checkpoint_rows(store) == []
    store.close()


def test_checkpoint_invalid_book_records_nothing(tmp_path):
    store, outcome = learner(tmp_path)
    notice = checkpoint_notice(1830, up_ask=float("nan"))
    assert outcome.observe_checkpoint(notice, now=notice.quote_at) == "invalid_book"
    assert checkpoint_rows(store) == []
    store.close()


def test_observe_hook_records_checkpoint_and_only_then(tmp_path):
    store = SQLiteHotStore(tmp_path / "checkpoint-hook.sqlite")
    # Production drives observe() through PolymarketResearch, whose
    # initialize() also creates the outcomes table observe() reads.
    from parlay_bot.perpetuals.polymarket_research import PolymarketResearch
    research = PolymarketResearch(store)
    research.initialize()
    outcome = research.learner
    now = datetime.now(UTC)
    # A live-shaped notice whose quote is fresh and 1830 s into its window.
    live = checkpoint_notice(0)
    live = replace(
        live, issued=now - timedelta(seconds=1835),
        expires=now + timedelta(seconds=3600 - 1835),
        quote_at=now - timedelta(seconds=5), received_at=now,
        slug="btc-updown-1h-live-fixture",
    )
    outcome.observe(live)
    rows = checkpoint_rows(store)
    assert len(rows) == 1
    assert rows[0]["slug"] == live.slug
    # The same path at the early checkpoint records no checkpoint row.
    early = replace(
        live, issued=now - timedelta(seconds=46),
        expires=now + timedelta(seconds=3600 - 46),
        quote_at=now - timedelta(seconds=5), received_at=now,
        slug="btc-updown-1h-early-fixture",
    )
    outcome.observe(early)
    assert len(checkpoint_rows(store)) == 1
    store.close()
