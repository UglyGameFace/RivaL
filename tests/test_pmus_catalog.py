"""Polymarket US full-catalog recorder (record-only lane, 2026-12-01).

Replay tests against real gateway payloads captured live 2026-12-01
(a listing page sample across sports/culture/politics/finance and a
resolved sports market detail): listing parsing with the venue's own
side prices, the tiered snapshot cadence, covered-lane slug
exclusion, tier-due snapshot writes, and venue-published resolution
parsing (never inferred). Record only: this lane has no calls,
issuance, grading or gate to test.
"""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from parlay_bot.perpetuals import retention
from parlay_bot.perpetuals.pmus_catalog import (
    INTERVAL_FAR_SECONDS,
    INTERVAL_MONTH_SECONDS,
    INTERVAL_NEAR_SECONDS,
    INTERVAL_WEEK_SECONDS,
    PmusCatalogRecorder,
    parse_catalog_resolution,
    parse_listing_market,
    snapshot_interval_seconds,
)
from parlay_bot.storage.hot import SQLiteHotStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmus"
T0 = datetime(2026, 12, 1, 23, 30, 0, tzinfo=UTC)


def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


def _store(tmp_path):
    return SQLiteHotStore(tmp_path / "pmus_catalog.sqlite")


def _listing_rows():
    payload = _fixture("catalog_listing.json")
    return [parse_listing_market(m) for m in payload["markets"]]


def _row(slug, *, end, category="politics", long_price=0.4):
    return {
        "market_id": slug, "slug": slug, "category": category,
        "question": "Q?", "market_type": "binary",
        "start_date": "2026-11-01T00:00:00Z",
        "end_date": end, "fee_coefficient": 0.11,
        "status": "MARKET_STATUS_OPEN",
        "long_label": "Yes", "short_label": "No",
        "long_price": long_price, "short_price": 0.6,
    }


# -- listing parsing ---------------------------------------------------------


def test_listing_fixture_parses_all_categories():
    rows = _listing_rows()
    assert all(row is not None for row in rows)
    by_category = {row["category"]: row for row in rows}
    assert set(by_category) == {"sports", "culture", "politics", "finance"}
    sports = by_category["sports"]
    assert sports["long_label"] == "Yes"
    assert sports["long_price"] == 0.34
    assert sports["short_price"] == 0.661


def test_listing_one_sided_market_keeps_null_price():
    culture = {row["category"]: row for row in _listing_rows()}["culture"]
    assert culture["long_price"] == 0.01
    assert culture["short_price"] is None  # empty side stays NULL, never 0


def test_listing_market_without_identity_is_rejected():
    assert parse_listing_market({"slug": "x"}) is None
    assert parse_listing_market({"id": "1"}) is None
    assert parse_listing_market("nope") is None


# -- cadence tiers -------------------------------------------------------------


def test_snapshot_interval_tiers():
    def at(**delta):
        return T0 + timedelta(**delta)

    assert snapshot_interval_seconds(at(hours=1), now=T0) \
        == INTERVAL_NEAR_SECONDS
    assert snapshot_interval_seconds(at(days=3), now=T0) \
        == INTERVAL_WEEK_SECONDS
    assert snapshot_interval_seconds(at(days=20), now=T0) \
        == INTERVAL_MONTH_SECONDS
    assert snapshot_interval_seconds(at(days=90), now=T0) \
        == INTERVAL_FAR_SECONDS
    # Past end but still listed open: near tier (resolution imminent).
    assert snapshot_interval_seconds(at(hours=-2), now=T0) \
        == INTERVAL_NEAR_SECONDS
    assert snapshot_interval_seconds(None, now=T0) \
        == INTERVAL_MONTH_SECONDS


# -- recording -------------------------------------------------------------------


def test_record_page_snapshots_new_markets_once_per_tier(tmp_path):
    recorder = PmusCatalogRecorder(_store(tmp_path))
    rows = _listing_rows()
    first = recorder.record_page(rows, now=T0, covered=set())
    assert first["seen"] == len(rows)
    assert first["new"] == len(rows)
    assert first["snapshots"] == len(rows)
    # Half an hour later every fixture market is inside its tier
    # interval (the nearest ends ~15 days out), so nothing re-writes.
    second = recorder.record_page(
        rows, now=T0 + timedelta(minutes=30), covered=set())
    assert second["new"] == 0
    assert second["snapshots"] == 0
    assert len(recorder.snapshots()) == len(rows)
    assert recorder.category_counts() == {
        "sports": 1, "culture": 1, "politics": 1, "finance": 1}


def test_near_market_resnapshots_after_its_hour(tmp_path):
    recorder = PmusCatalogRecorder(_store(tmp_path))
    end = (T0 + timedelta(hours=2)).isoformat()
    row = _row("near-1", end=end)
    recorder.record_page([row], now=T0, covered=set())
    again = recorder.record_page(
        [row], now=T0 + timedelta(minutes=30), covered=set())
    assert again["snapshots"] == 0
    later = recorder.record_page(
        [row], now=T0 + timedelta(hours=1, seconds=1), covered=set())
    assert later["snapshots"] == 1
    assert len(recorder.snapshots()) == 2


def test_covered_lane_slugs_are_excluded(tmp_path):
    store = _store(tmp_path)
    recorder = PmusCatalogRecorder(store)
    recorder.initialize()
    with store.connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS rival_pmus_markets "
            "(slug TEXT)")
        conn.execute(
            "INSERT INTO rival_pmus_markets (slug) VALUES ('covered-1')")
    covered = recorder.covered_slugs()
    assert covered == {"covered-1"}
    end = (T0 + timedelta(days=3)).isoformat()
    receipt = recorder.record_page(
        [_row("covered-1", end=end), _row("fresh-1", end=end)],
        now=T0, covered=covered)
    assert receipt["covered"] == 1
    assert receipt["new"] == 1
    assert [m["slug"] for m in recorder.markets()] == ["fresh-1"]


# -- settlement read-back ---------------------------------------------------------


def test_resolution_parse_from_resolved_detail_fixture():
    resolution = parse_catalog_resolution(
        _fixture("catalog_resolved_detail.json"))
    assert resolution == {"outcome_label": "Chargers",
                          "outcome_value": 1.0}


def test_resolution_parse_variants():
    def detail(status, long_price, long="Yes", short="No"):
        return {"market": {
            "status": status,
            "marketSides": [
                {"description": long, "price": str(long_price),
                 "long": True},
                {"description": short,
                 "price": str(1 - long_price) if long_price else "1",
                 "long": False},
            ],
        }}

    assert parse_catalog_resolution(
        detail("MARKET_STATUS_RESOLVED", 0)) == {
            "outcome_label": "No", "outcome_value": 0.0}
    assert parse_catalog_resolution(
        detail("MARKET_STATUS_RESOLVED", 0.5)) == {
            "outcome_label": "50-50", "outcome_value": 0.5}
    assert parse_catalog_resolution(
        detail("MARKET_STATUS_CANCELLED", 0.3)) == {
            "outcome_label": "cancelled", "outcome_value": 0.5}
    # Not final yet, or resolved without endpoint prices: never guessed.
    assert parse_catalog_resolution(
        detail("MARKET_STATUS_OPEN", 1)) is None
    assert parse_catalog_resolution(
        detail("MARKET_STATUS_RESOLVED", 0.7)) is None


def test_due_settlements_and_record_resolution(tmp_path):
    recorder = PmusCatalogRecorder(_store(tmp_path))
    past = (T0 - timedelta(hours=1)).isoformat()
    future = (T0 + timedelta(days=2)).isoformat()
    recorder.record_page(
        [_row("due-1", end=past), _row("later-1", end=future)],
        now=T0, covered=set())
    due = recorder.due_settlements(now=T0)
    assert [item["slug"] for item in due] == ["due-1"]
    key = due[0]["market_key"]
    assert recorder.record_resolution(
        key, {"outcome_label": "Yes", "outcome_value": 1.0}, now=T0)
    # Idempotent: a second write cannot overwrite a stored outcome.
    assert not recorder.record_resolution(
        key, {"outcome_label": "No", "outcome_value": 0.0}, now=T0)
    assert recorder.due_settlements(now=T0) == []
    market = recorder.markets()[0]
    assert market["outcome_label"] == "Yes"
    assert market["outcome_value"] == 1.0
    # Resolved markets take no further snapshots.
    receipt = recorder.record_page(
        [_row("due-1", end=past)], now=T0 + timedelta(hours=2),
        covered=set())
    assert receipt["snapshots"] == 0


# -- retention ---------------------------------------------------------------------


def test_aged_tables_carry_catalog_snapshots():
    entries = {(table, days) for table, _column, days in retention.AGED_TABLES}
    assert ("rival_pmus_catalog_snapshots", 35) in entries


def test_retention_boundary_34_kept_36_deleted(tmp_path):
    store = _store(tmp_path)
    recorder = PmusCatalogRecorder(store)
    recorder.initialize()
    now = datetime(2027, 1, 15, 17, 0, 0, tzinfo=UTC)
    end = (now + timedelta(days=10)).isoformat()
    recorder.record_page([_row("keep-1", end=end)], now=now, covered=set())
    key = recorder.markets()[0]["market_key"]
    with store.connect() as conn:
        for age_days in (34, 36):
            stamp = (now - timedelta(days=age_days)).isoformat()
            conn.execute(
                "INSERT INTO rival_pmus_catalog_snapshots "
                "(market_key, snapshot_at, long_price) VALUES (?, ?, 0.5)",
                (key, stamp))
    done = retention.run(store, now=now)
    assert done["older_than_35d:rival_pmus_catalog_snapshots"] == 1
    assert len(recorder.markets()) == 1  # dimension is permanent
