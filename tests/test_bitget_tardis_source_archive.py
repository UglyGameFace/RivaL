"""Bitget Tardis public sample day integrity, bounded retrieval and private receipts."""
from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from parlay_bot.research import bitget_tardis_source_archive as tardis_archive
from parlay_bot.research.bitget_tardis_source_archive import (
    MAX_COMPRESSED_BYTES,
    SCHEMA,
    SOURCE,
    obtain,
    publish,
    sha,
    validate_selection,
    verify_gzip_csv,
)
from parlay_bot.research.free_history import HistoryImportError

NOW = datetime(2026, 11, 2, tzinfo=UTC)
COLUMNS = {
    "trades": ("exchange,symbol,timestamp,local_timestamp,id,side,price,amount\n"
               "bitget-futures,BTCUSDT,1733011200100000,1733011200200000,1,buy,90000,0.1\n"),
    "incremental_book_L2": (
        "exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount\n"
        "bitget-futures,BTCUSDT,1733011200100000,1733011200200000,true,bid,90000,10\n"
        "bitget-futures,BTCUSDT,1733011200300000,1733011200400000,false,ask,90001,0\n"
    ),
}


def fixture(tmp_path, family, *, body=None):
    dest = tmp_path / "test.csv.gz"
    dest.write_bytes(gzip.compress(
        (body if body is not None else COLUMNS[family]).encode(),
        mtime=0,
    ))
    return dest


def test_exact_public_source_and_reject_old_or_fabricated():
    url = validate_selection(
        asset="BTC", family="trades", month="2024-12", now=NOW,
    )
    assert url == SOURCE + "/v1/bitget-futures/trades/2024/12/01/BTCUSDT.csv.gz"
    for month in ("2021-01", "2024-11", "2024-00", "2030-01", "../2026"):
        with pytest.raises(HistoryImportError):
            validate_selection(asset="BTC", family="trades", month=month, now=NOW)
    with pytest.raises(HistoryImportError):
        validate_selection(asset="DOGE", family="trades", month="2025-01", now=NOW)


@pytest.mark.parametrize("family,count", [("trades", 1), ("incremental_book_L2", 2)])
def test_real_original_gzip_csv_contract_and_no_false_month_completion(
    tmp_path, family, count,
):
    p = fixture(tmp_path, family)
    result = verify_gzip_csv(
        p, asset="BTC", month="2024-12", family=family, now=NOW,
    )
    assert result["source_rows"] == count
    assert result["full_historical_range_verified"] is False
    assert result["full_day_orderbook_continuity_verified"] is False
    if family == "incremental_book_L2":
        assert result["has_snapshot"] is True


@pytest.mark.parametrize("bad", [
    COLUMNS["trades"].replace("bitget-futures", "binance-futures"),
    COLUMNS["trades"].replace("BTCUSDT", "ETHUSDT"),
    COLUMNS["trades"].replace("1733011200200000", "1753011200200000"),
    COLUMNS["trades"].replace("90000,0.1", "nan,0.1"),
    COLUMNS["trades"].replace("90000,0.1", "90000,-1"),
    COLUMNS["trades"].replace(",buy,", ",wrong,"),
    "something,else\n1,2\n",
])
def test_wrong_source_and_timestamp_fails_closed(tmp_path, bad):
    path = fixture(tmp_path, "trades", body=bad)
    with pytest.raises(HistoryImportError):
        verify_gzip_csv(path, asset="BTC", month="2024-12", family="trades",
                        now=NOW)


def test_l2_days_use_the_family_decoded_budget_not_the_trades_one(
    tmp_path, monkeypatch,
):
    # The L2 fixture's field text is 134 chars: over a 100-char trades
    # budget, under a 1000-char L2 budget. Family selection, not the
    # shared cap, must decide.
    monkeypatch.setattr(tardis_archive, "MAX_DECOMPRESSED_BYTES", 100)
    monkeypatch.setattr(tardis_archive, "MAX_L2_DECOMPRESSED_BYTES", 1000)
    l2 = fixture(tmp_path, "incremental_book_L2")
    result = verify_gzip_csv(
        l2, asset="BTC", month="2024-12", family="incremental_book_L2",
        now=NOW,
    )
    assert result["source_rows"] == 2
    assert result["decoded_bytes"] == 134
    monkeypatch.setattr(tardis_archive, "MAX_DECOMPRESSED_BYTES", 50)
    trades = fixture(tmp_path, "trades")
    with pytest.raises(HistoryImportError, match="decoded size budget"):
        verify_gzip_csv(
            trades, asset="BTC", month="2024-12", family="trades", now=NOW,
        )


def test_l2_budget_still_fails_closed_and_reports_where(tmp_path, monkeypatch):
    monkeypatch.setattr(tardis_archive, "MAX_L2_DECOMPRESSED_BYTES", 100)
    path = fixture(tmp_path, "incremental_book_L2")
    with pytest.raises(HistoryImportError) as excinfo:
        verify_gzip_csv(
            path, asset="BTC", month="2024-12",
            family="incremental_book_L2", now=NOW,
        )
    assert "after 2 rows" in str(excinfo.value)
    assert "incremental_book_L2" in str(excinfo.value)


def test_gzip_corruption_rejected(tmp_path):
    path = fixture(tmp_path, "trades")
    path.write_bytes(path.read_bytes()[:12])
    with pytest.raises(HistoryImportError):
        verify_gzip_csv(path, asset="BTC", month="2024-12", family="trades",
                        now=NOW)


@pytest.mark.asyncio
async def test_public_endpoint_raw_gzip_and_private_drive_readbacks(tmp_path):
    original = gzip.compress(COLUMNS["trades"].encode(), mtime=0)

    def route(req):
        assert req.url.host == "datasets.tardis.dev"
        assert req.url.path.endswith("/2024/12/01/BTCUSDT.csv.gz")
        return httpx.Response(
            200, content=original,
            headers={"Content-Type": "application/gzip"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
        saved, url = await obtain(
            client, asset="BTC", family="trades",
            month="2024-12", root=tmp_path, now=NOW,
        )
    assert saved.read_bytes() == original
    metrics = verify_gzip_csv(
        saved, asset="BTC", family="trades", month="2024-12", now=NOW,
    )
    drive = SimpleNamespace(
        folders=SimpleNamespace(history="history", manifests="manifests"),
        ensure_history_file=AsyncMock(return_value=SimpleNamespace(file_id="h")),
        ensure_manifest_file=AsyncMock(return_value=SimpleNamespace(file_id="m")),
        verify_downloaded_artifact=AsyncMock(),
    )
    result = await publish(
        drive, source=saved, asset="BTC", family="trades", month="2024-12",
        url=url, metrics=metrics, root=tmp_path,
    )
    assert result["status"] == "verified_private_source_day"
    assert result["drive_sha256_readback_verified"] is True
    assert result["whole_month_verified"] is False
    assert drive.verify_downloaded_artifact.await_count == 2
    proof = json.loads(next(tmp_path.glob("*.manifest.json")).read_text())
    assert proof["schema_version"] == SCHEMA
    assert proof["model_training_eligible"] is False
    assert proof["entire_month_coverage_verified"] is False
    data = next(tmp_path.glob("*.csv.gz")).read_bytes()
    assert sha(data) == result["source_sha256"]
    assert hashlib.sha256(data).hexdigest() == proof["original_sha256"]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", [
    "https://datasets.tardis.dev/v1/download/123.csv.gz",
    "https://cdn.tardis.dev/objects/signed/BTCUSDT.csv.gz",
    "https://tardis-bucket.s3.amazonaws.com/BTCUSDT.csv.gz?token=secret",
    "https://d123456abcdef.cloudfront.net/signed/BTCUSDT.csv.gz",
    "https://s3.us-east-1.wasabisys.com/tardis-sample/BTCUSDT.csv.gz?signature=redacted",
])
async def test_documented_public_sample_redirects_are_bounded_and_source_verified(
    tmp_path, destination,
):
    original = gzip.compress(COLUMNS["trades"].encode(), mtime=0)
    requests = []

    def route(req):
        requests.append(str(req.url))
        if req.url.host == "datasets.tardis.dev" and req.url.path.startswith("/v1/bitget-futures/"):
            return httpx.Response(302, headers={"Location": destination})
        assert str(req.url) == destination
        return httpx.Response(200, content=original,
                              headers={"Content-Type": "application/gzip"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
        saved, source_url = await obtain(
            client, asset="BTC", family="trades", month="2024-12",
            root=tmp_path, now=NOW,
        )
    assert len(requests) == 2
    assert source_url == validate_selection(
        asset="BTC", family="trades", month="2024-12", now=NOW,
    )
    assert saved.read_bytes() == original
    assert verify_gzip_csv(saved, asset="BTC", family="trades",
                           month="2024-12", now=NOW)["source_rows"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", [
    "http://datasets.tardis.dev/unsafe",
    "https://localhost/internal",
    "https://127.0.0.1/internal",
    "https://not-tardis.example/data",
    "https://datasets.tardis.dev.evil.example/data",
    "https://test.amazonaws.com:8443/unsafe",
    "https://s3.us-east-2.wasabisys.com/unverified-storage-origin",
    "https://user:pass@datasets.tardis.dev/private",
])
async def test_tardis_redirect_fails_closed_before_unsafe_get(tmp_path, destination):
    seen = []

    def route(req):
        seen.append(str(req.url))
        return httpx.Response(302, headers={"Location": destination})

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
        with pytest.raises(HistoryImportError, match="untrusted origin"):
            await obtain(
                client, asset="BTC", family="trades",
                month="2024-12", root=tmp_path, now=NOW,
            )
    assert len(seen) == 1
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.asyncio
async def test_dataset_redirect_cycle_cannot_loop_or_escape_byte_budget(tmp_path):
    seen = []

    def route(req):
        seen.append(str(req.url))
        return httpx.Response(
            302, headers={"Location": "/v1/another/" + str(len(seen))},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
        with pytest.raises(HistoryImportError, match="redirected too often"):
            await obtain(client, asset="BTC", family="trades", month="2024-12",
                         root=tmp_path, now=NOW)
    assert len(seen) == 3
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.asyncio
async def test_redirect_or_access_restriction_does_not_bypass_site(tmp_path):
    for code in (302, 403, 451):
        def route(_, status=code):
            return httpx.Response(
                status, headers={"Location": "https://not-tardis.example/data"},
            )
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
            with pytest.raises(HistoryImportError):
                await obtain(
                    client, asset="BTC", family="trades",
                    month="2024-12", root=tmp_path, now=NOW,
                )
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.asyncio
async def test_drive_readback_accepts_every_size_the_download_allows(tmp_path):
    """L2 book days above Drive's 64 MiB default must still verify on read-back."""
    source = tmp_path / "BTCUSDT.csv.gz"
    source.write_bytes(gzip.compress(COLUMNS["trades"].encode(), mtime=0))
    metrics = verify_gzip_csv(
        source, asset="BTC", family="trades", month="2024-12", now=NOW,
    )
    drive = SimpleNamespace(
        folders=SimpleNamespace(history="history", manifests="manifests"),
        ensure_history_file=AsyncMock(return_value=SimpleNamespace(file_id="h")),
        ensure_manifest_file=AsyncMock(return_value=SimpleNamespace(file_id="m")),
        verify_downloaded_artifact=AsyncMock(),
    )
    await publish(
        drive, source=source, asset="BTC", family="trades", month="2024-12",
        url="https://datasets.tardis.dev/x", metrics=metrics, root=tmp_path,
    )
    data_call = drive.verify_downloaded_artifact.await_args_list[0].kwargs
    assert data_call["parent_id"] == "history"
    assert data_call.get("max_bytes", 64 * 1024 * 1024) >= MAX_COMPRESSED_BYTES
