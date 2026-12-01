"""Live stream relay (LIVE-RELAY-SPEC.md): bot-side streamer tests.

Covers the spec's merge-blocking bot proofs: emit never blocks and
never raises on the issuance path (including with the endpoint
blackholed), spool replay preserves order across a restart, counts are
absolute and seeded exactly, and the canonical body + HMAC match an
independent (Node) implementation byte for byte.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import pytest

from parlay_bot.perpetuals import live_stream
from parlay_bot.perpetuals.live_stream import (
    LiveStreamer,
    canonical_body,
    sign_body,
)

SECRET = "test-stream-secret-that-is-long-enough-32"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def make_streamer(tmp_path: Path, transport, **kwargs) -> LiveStreamer:
    kwargs.setdefault("secret", SECRET)
    kwargs.setdefault("epoch", "test-epoch")
    kwargs.setdefault("coalesce_seconds", 0.05)
    kwargs.setdefault("heartbeat_seconds", 60.0)
    return LiveStreamer(transport=transport, **kwargs)


class Capture:
    def __init__(self, result=None):
        self.batches: list[dict] = []
        self.bodies: list[bytes] = []
        self.result = result or {"applied": 1, "need_resync": False}

    def __call__(self, url, body, signature):
        assert sign_body(SECRET, body) == signature
        self.bodies.append(body)
        self.batches.append(json.loads(body))
        return self.result


def test_canonical_body_and_signature_match_node_vector():
    # Vector generated independently with Node's crypto.createHmac over
    # the canonical serialization; the collector verifies with
    # WebCrypto over the raw bytes, so both sides must agree exactly.
    batch = {
        "v": 1, "sent_at": "2026-12-01T00:00:00+00:00", "seq_last": 1,
        "seq_first": 1, "epoch": "vec-epoch",
        "events": [{"type": "counts", "id": "vec-epoch:1",
                    "counts": {"issued_total": 7}}],
    }
    body = canonical_body(batch)
    assert body == (
        b'{"epoch":"vec-epoch","events":[{"counts":{"issued_total":7},'
        b'"id":"vec-epoch:1","type":"counts"}],'
        b'"sent_at":"2026-12-01T00:00:00+00:00","seq_first":1,"seq_last":1,'
        b'"v":1}')
    assert sign_body("vector-secret-that-is-long-enough-32", body) == (
        "8cff7a9dd0bbffe5afbfa11ddeca728e4637e4de42f947726a837913c2c82252")


def test_emit_never_blocks_and_counts_drops(tmp_path):
    streamer = make_streamer(tmp_path, Capture(), queue_max=10)
    for i in range(50):
        streamer.emit("recent_call", row={"call_id": f"c{i}"})
    assert streamer.dropped == 40
    assert len(streamer._queue) == 10


def test_spool_replay_preserves_order_across_restart(tmp_path):
    spool = tmp_path / "spool.jsonl"
    first = make_streamer(tmp_path, Capture(), spool_path=spool)
    for i in range(3):
        first.emit("recent_call", row={"call_id": f"c{i}"})
    second = make_streamer(tmp_path, Capture(), spool_path=spool)
    replayed = second._spool_replay()
    assert [e["row"]["call_id"] for e in replayed] == ["c0", "c1", "c2"]
    assert [e["id"] for e in replayed] == [
        "test-epoch:1", "test-epoch:2", "test-epoch:3"]


def test_counts_seed_and_hooks_stay_absolute(tmp_path):
    streamer = make_streamer(tmp_path, Capture())
    streamer.seed_counts(
        issued_total=100, settled_total=80,
        issued_marks=[NOW - timedelta(hours=1), NOW - timedelta(hours=2)],
        settled_marks=[NOW - timedelta(hours=1)],
    )
    assert streamer.counts_snapshot() == {
        "issued_total": 100, "settled_total": 80,
        "issued_24h": 2, "settled_24h": 1}
    streamer.note_issued(at=NOW)
    streamer.note_settled(at=NOW)
    assert streamer.counts_snapshot() == {
        "issued_total": 101, "settled_total": 81,
        "issued_24h": 3, "settled_24h": 2}
    # Marks older than the window age out of the 24h counters only.
    streamer.note_issued(at=NOW + timedelta(hours=25))
    snap = streamer.counts_snapshot()
    assert snap["issued_total"] == 102
    assert snap["issued_24h"] == 1


@pytest.mark.asyncio
async def test_flush_sends_snapshot_first_and_coalesced_counts(tmp_path):
    capture = Capture()
    streamer = make_streamer(tmp_path, capture)
    streamer.seed_counts(issued_total=5, settled_total=4,
                         issued_marks=[], settled_marks=[])
    streamer.emit("recent_call", row={"call_id": "c1", "asset": "BTC"})
    streamer.note_issued(at=NOW)
    task = streamer.start()
    try:
        await asyncio.sleep(0.3)
    finally:
        await streamer.stop()
    assert task is not None
    assert capture.batches, "the flush task sent at least one batch"
    events = capture.batches[0]["events"]
    assert events[0]["type"] == "snapshot"
    assert events[0]["state"]["counts"]["issued_total"] == 6
    counts_events = [e for e in events if e["type"] == "counts"]
    assert len(counts_events) == 1, "counts coalesce to one event per batch"
    assert counts_events[0]["counts"]["issued_total"] == 6


@pytest.mark.asyncio
async def test_flush_failure_requeues_and_never_raises(tmp_path):
    def blackhole(url, body, signature):
        raise OSError("endpoint down")

    streamer = make_streamer(tmp_path, blackhole)
    streamer.emit("recent_call", row={"call_id": "c1"})
    streamer.start()
    try:
        await asyncio.sleep(0.35)
    finally:
        await streamer.stop()
    assert streamer.last_flush_ok is False
    assert len(streamer._queue) == 1, "failed batches requeue their events"
    assert streamer._queue[0]["row"]["call_id"] == "c1"


@pytest.mark.asyncio
async def test_resync_response_rearms_snapshot(tmp_path):
    capture = Capture(result={"applied": 0, "need_resync": True})
    streamer = make_streamer(tmp_path, capture, heartbeat_seconds=0.1)
    streamer.emit("recent_call", row={"call_id": "c1"})
    streamer.start()
    try:
        await asyncio.sleep(0.3)
    finally:
        await streamer.stop()
    assert len(capture.batches) >= 2
    assert all(b["events"][0]["type"] == "snapshot" for b in capture.batches), \
        "while the relay asks for resync, every batch leads with a snapshot"


def test_flush_once_sends_blocks_without_heartbeat(tmp_path):
    capture = Capture()
    streamer = make_streamer(tmp_path, capture)
    streamer.emit("live_grading", block={"id": "late_window", "status": "ACCRUAL"})
    assert streamer.flush_once() is True
    events = capture.batches[0]["events"]
    assert [e["type"] for e in events] == ["snapshot", "live_grading"]
    assert not any(e["type"] == "host_health" for e in events), \
        "a one-shot emitter must never claim the bot's liveness"


def test_flush_once_failure_is_contained(tmp_path):
    def blackhole(url, body, signature):
        raise OSError("endpoint down")

    streamer = make_streamer(tmp_path, blackhole)
    streamer.emit("live_grading", block={"id": "x"})
    assert streamer.flush_once() is False


def test_build_from_env_gating(monkeypatch):
    monkeypatch.delenv("RIVAL_LIVE_STREAM_ENABLED", raising=False)
    monkeypatch.delenv("RIVAL_STREAM_HMAC_SECRET", raising=False)
    assert live_stream.build_from_env() is None
    monkeypatch.setenv("RIVAL_LIVE_STREAM_ENABLED", "1")
    assert live_stream.build_from_env() is None, \
        "enabled without a provisioned secret stays dark"
    monkeypatch.setenv("RIVAL_STREAM_HMAC_SECRET", "short")
    assert live_stream.build_from_env() is None
    monkeypatch.setenv("RIVAL_STREAM_HMAC_SECRET", SECRET)
    streamer = live_stream.build_from_env(spool=False)
    assert streamer is not None


def test_hook_facade_is_noop_when_dark():
    live_stream.configure(None)
    live_stream.emit("recent_call", row={"call_id": "c1"})  # must not raise
    live_stream.note_issued(at=NOW)
    live_stream.note_settled(at=NOW)
    assert live_stream.get_streamer() is None


class _FakeConn:
    def __init__(self, totals, issued_marks, settled_marks):
        self._totals = totals
        self._issued = issued_marks
        self._settled = settled_marks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        conn = self

        class _Result:
            def fetchone(self):
                return conn._totals

            def fetchall(self):
                if "settled_at" in sql and "WHERE settled_at" in sql:
                    return [{"settled_at": m} for m in conn._settled]
                return [{"issued_at": m} for m in conn._issued]

        return _Result()


class _FakeStore:
    def __init__(self, totals, issued_marks, settled_marks):
        self._conn = _FakeConn(totals, issued_marks, settled_marks)

    def connect(self):
        return self._conn


def test_seed_counts_from_store_reads_absolute_totals(tmp_path):
    streamer = make_streamer(tmp_path, Capture())
    store = _FakeStore(
        {"issued_total": 14468, "settled_total": 9988},
        [NOW - timedelta(hours=3)], [NOW - timedelta(hours=2)])
    live_stream.seed_counts_from_store(streamer, store)
    assert streamer.counts_snapshot() == {
        "issued_total": 14468, "settled_total": 9988,
        "issued_24h": 1, "settled_24h": 1}


@pytest.fixture(params=["sqlite", "postgres"])
def seed_engine_store(request, tmp_path):
    """A real hot store on each engine the bot runs, holding a minimal
    perp_forward_audit table (the seed reads only issued_at/settled_at).

    The fake store above pattern-matches SQL text and returns canned
    rows, so it cannot catch dialect-invalid SQL. This fixture runs the
    seed's exact SQL through the real translation layer on real
    engines: SQLite locally, PostgreSQL in CI (RIVAL_TEST_DATABASE_URL).
    """
    from parlay_bot.storage.hot import PostgresHotStore, SQLiteHotStore

    if request.param == "sqlite":
        store = SQLiteHotStore(tmp_path / "seed.sqlite")
        try:
            yield store
        finally:
            store.close()
        return
    dsn = os.getenv("RIVAL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("PostgreSQL CI service required")
    import psycopg
    from psycopg import sql

    schema = "seed_test_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        parts = urlsplit(dsn)
        query = dict(parse_qsl(parts.query))
        query["options"] = (
            query.get("options", "") + f" -c search_path={schema}").strip()
        scoped_url = urlunsplit(
            parts._replace(query=urlencode(query, quote_via=quote)))
        store = PostgresHotStore(scoped_url)
        try:
            yield store
        finally:
            store.close()
            connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(
                    sql.Identifier(schema)))


def test_seed_counts_from_store_on_real_engines(tmp_path, seed_engine_store):
    """Regression (2026-12-01): the seed's settled-total aggregate was
    SUM(settled_at IS NOT NULL) — a bare boolean inside SUM. SQLite
    accepts that (booleans are 0/1 there); PostgreSQL has no
    sum(boolean) and raised UndefinedFunction, so the production seed
    failed at every bot start, the streamer's counts stayed unseeded,
    and the board's live counts stayed null. Pin the seed's SQL against
    both real engines so a dialect-only form cannot come back."""
    now = datetime.now(UTC)
    rows = [
        (now - timedelta(hours=3), now - timedelta(hours=2)),
        (now - timedelta(hours=5), now - timedelta(hours=4)),
        (now - timedelta(hours=1), None),
        (now - timedelta(hours=30), now - timedelta(hours=29)),
        (now - timedelta(hours=40), None),
    ]
    with seed_engine_store.connect() as conn:
        conn.execute(
            "CREATE TABLE perp_forward_audit "
            "(issued_at TEXT, settled_at TEXT)")
        for issued, settled in rows:
            conn.execute(
                "INSERT INTO perp_forward_audit (issued_at, settled_at) "
                "VALUES (?, ?)",
                (issued.isoformat(),
                 settled.isoformat() if settled is not None else None))
    streamer = make_streamer(tmp_path, Capture())
    live_stream.seed_counts_from_store(streamer, seed_engine_store)
    assert streamer.counts_snapshot() == {
        "issued_total": 5, "settled_total": 3,
        "issued_24h": 3, "settled_24h": 2}
    streamer.note_issued(at=now)
    assert streamer.counts_snapshot()["issued_total"] == 6
    assert streamer.counts_snapshot()["issued_24h"] == 4


def test_snapshot_state_carries_cached_blocks(tmp_path):
    streamer = make_streamer(tmp_path, Capture())
    streamer.emit("scopes", scope={"id": "scope-a", "forward_gain": 0.5})
    streamer.emit("promotion", slot="BTC|okx|USDT|5",
                  champion_family="flow_v3", promoted_at=NOW.isoformat(),
                  evidence_ref="ab" * 32)
    streamer.emit("recent_call", row={"call_id": "c1"})
    streamer.emit("call_graded", call_id="c1", outcome_up=1, brier=0.16,
                  settled_at=NOW.isoformat())
    state = streamer.snapshot_state()
    assert state["scopes"] == [{"id": "scope-a", "forward_gain": 0.5}]
    assert state["promotions"]["BTC|okx|USDT|5"]["champion_family"] == "flow_v3"
    assert state["recent_calls"][0]["status"] == "graded"
    assert state["recent_calls"][0]["brier"] == 0.16


def test_default_transport_sends_browser_user_agent(monkeypatch):
    # Cloudflare's edge bans urllib's default Python-urllib User-Agent
    # (403 error 1010, measured live 2026-12-01), so the default
    # transport must present a browser identity or no flush ever
    # reaches the collector.
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"applied": 1, "need_resync": false}'

    def fake_urlopen(req, timeout=None):
        captured["req"] = req
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(live_stream.urlrequest, "urlopen", fake_urlopen)
    result = live_stream._default_transport(
        "https://collector.example/stream/ingest", b"{}", "sig-abc")
    assert result == {"applied": 1, "need_resync": False}
    req = captured["req"]
    assert req.get_header("User-agent") == live_stream.STREAM_USER_AGENT
    assert "Python-urllib" not in req.get_header("User-agent")
    assert req.get_header("Content-type") == "application/json"
    assert req.get_header("X-stream-signature") == "sig-abc"


def test_env_names_do_not_leak_into_spool_default(monkeypatch, tmp_path):
    # The spool default is a plain relative filename; nothing about the
    # operator or any credential may appear in stream artifacts.
    monkeypatch.setenv("RIVAL_LIVE_STREAM_ENABLED", "1")
    monkeypatch.setenv("RIVAL_STREAM_HMAC_SECRET", SECRET)
    monkeypatch.delenv("RIVAL_STREAM_SPOOL_PATH", raising=False)
    streamer = live_stream.build_from_env()
    assert streamer is not None
    assert streamer._spool_path == Path("live_stream_spool.jsonl")
    assert SECRET not in str(streamer._spool_path)
    assert os.sep not in str(streamer._spool_path)
