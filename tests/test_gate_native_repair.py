"""Duplicate Gate native month manifest diagnosis and repair."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from parlay_bot.research import gate_native_repair as repair
from parlay_bot.research.free_history import HistoryImportError

RAW_SHA = "a" * 64
MONTH = "2023-04"


def _rows(stamp: str, *, close_b: str = "100") -> bytes:
    rows = []
    for idx, close in enumerate(("100", close_b)):
        rows.append({
            "venue": "gate", "contract": "BTC_USDT", "quote": "USDT",
            "interval_minutes": 5,
            "opened_at": f"2023-04-01T00:0{idx * 5}:00+00:00",
            "closed_at": f"2023-04-01T00:0{idx * 5 + 4}:59.999000+00:00",
            "first_observed_at": stamp,
            "open": "100", "high": "101", "low": "99", "close": close,
            "volume_contracts": "10", "volume_base": 1000.0, "trades": -1,
        })
    return "".join(
        json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n"
        for r in rows
    ).encode()


def _manifest(data: bytes, *, stamp: str,
              provenanced: bool = True) -> tuple[str, bytes]:
    data_sha = hashlib.sha256(data).hexdigest()
    name = f"gate-BTC_USDT-USDT-5m-{MONTH}--{data_sha[:16]}.manifest.json"
    body = {
        "schema_version": "rival-source-native-v1",
        "data_sha256": data_sha,
        "file": f"gate-BTC_USDT-USDT-5m-{MONTH}--{data_sha[:16]}.ndjson",
        "records": 2,
        "first_observed_at": stamp,
    }
    if provenanced:
        body["source_archive_sha256"] = RAW_SHA
        body["source_api_recovered_count"] = 0
    else:
        # The other publisher's shape: a generic source key, no Gate
        # source-archive provenance at all.
        body["source_sha256"] = RAW_SHA
    return name, (json.dumps(body, sort_keys=True, indent=2) + "\n").encode()


class _Stream:
    def __init__(self, payload: bytes):
        self.status_code = 200
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        yield self._payload


class FakeDrive:
    """In-memory Drive: two native manifests for one month, their data
    files, and the immutable raw receipt manifest."""

    DRIVE_URL = "https://www.googleapis.com/drive/v3"

    def __init__(self, *, close_b_second: str = "100",
                 second_provenanced: bool = True):
        self.folders = SimpleNamespace(
            root="root", history="history", manifests="manifests",
            staging="staging", models=None, reports=None,
        )
        self.files: dict[str, dict] = {}
        self.trashed: list[str] = []
        data_a = _rows("2023-05-01T00:00:00+00:00")
        data_b = _rows("2023-06-01T00:00:00+00:00", close_b=close_b_second)
        name_a, manifest_a = _manifest(data_a, stamp="2023-05-01")
        name_b, manifest_b = _manifest(
            data_b, stamp="2023-06-01", provenanced=second_provenanced)
        self._add("manifest-a", name_a, manifest_a, "manifests",
                  created="2023-05-01T00:00:00Z")
        self._add("manifest-b", name_b, manifest_b, "manifests",
                  created="2023-06-01T00:00:00Z")
        self._add("data-a", json.loads(manifest_a)["file"], data_a, "history")
        self._add("data-b", json.loads(manifest_b)["file"], data_b, "history")
        raw_name = (
            "gatebulk-futures_usdt-BTC_USDT-candlesticks_5m-"
            f"{MONTH}--{RAW_SHA[:16]}.manifest.json"
        )
        self._add("raw-1", raw_name, b"{}", "manifests",
                  created="2023-04-02T00:00:00Z")
        self._client = self

    def _add(self, file_id, name, payload, parent, *, created="2023-01-01T00:00:00Z"):
        self.files[file_id] = {
            "id": file_id, "name": name, "parents": [parent],
            "appProperties": {"rival_kind": "manifest"},
            "createdTime": created, "size": str(len(payload)),
            "md5Checksum": hashlib.md5(
                payload, usedforsecurity=False).hexdigest(),
            "trashed": False, "_bytes": payload,
        }

    async def _verify_folder_boundary(self):
        return None

    @staticmethod
    def _escape_query(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    async def _headers(self):
        return {}

    async def _trash_file(self, obj):
        self.files[obj.file_id]["trashed"] = True
        self.trashed.append(obj.file_id)

    async def get(self, url, *, params, headers):
        query = params.get("q", "")
        visible = [f for f in self.files.values() if not f["trashed"]]
        if "gatebulk-futures_usdt-" in query:
            rows = [f for f in visible
                    if f["name"].startswith("gatebulk-futures_usdt-")]
        elif "name = '" in query:
            wanted = query.split("name = '", 1)[1].rstrip("'")
            rows = [f for f in visible if f["name"] == wanted]
        else:
            rows = [f for f in visible
                    if f["parents"] == ["manifests"]
                    and f["name"].startswith("gate-")]
        return httpx.Response(200, json={"files": [
            {k: v for k, v in f.items() if not k.startswith("_")}
            for f in rows
        ]})

    def stream(self, method, url, *, params, headers, follow_redirects=False):
        file_id = url.rsplit("/", 1)[1]
        return _Stream(self.files[file_id]["_bytes"])


def test_duplicate_groups_and_signature_compare():
    entries = [
        {"asset": "BTC", "month": MONTH, "sha16": "1" * 16,
         "created_time": "2023-05-01", "name": "a"},
        {"asset": "BTC", "month": MONTH, "sha16": "2" * 16,
         "created_time": "2023-06-01", "name": "b"},
        {"asset": "ETH", "month": MONTH, "sha16": "3" * 16,
         "created_time": "2023-05-01", "name": "c"},
    ]
    groups = repair.duplicate_groups(entries)
    assert list(groups) == [("BTC", MONTH)]
    left = repair.candle_signatures(_rows("2023-05-01T00:00:00+00:00"))
    right = repair.candle_signatures(_rows("2023-06-01T00:00:00+00:00"))
    assert repair.compare_signatures(left, right)["content_identical"] is True
    changed = repair.candle_signatures(
        _rows("2023-06-01T00:00:00+00:00", close_b="999"))
    assert repair.compare_signatures(left, changed)["content_identical"] is False


@pytest.mark.asyncio
async def test_diagnose_verifies_duplicate_group():
    drive = FakeDrive()
    report = await repair.diagnose(drive)
    assert report["duplicate_group_count"] == 1
    group = report["duplicate_groups"][0]
    assert (group["asset"], group["month"]) == ("BTC", MONTH)
    assert group["all_members_verified"] is True
    assert group["content_identical_across_group"] is True
    assert all(m["data_sha256_verified"] for m in group["members"])
    assert all(m["source_matches_raw_receipt"] for m in group["members"])


@pytest.mark.asyncio
async def test_resolve_trashes_only_the_later_manifest():
    drive = FakeDrive()
    result = await repair.resolve(drive, trash_file_id="manifest-b")
    assert result["action"] == "trashed_duplicate_manifest"
    assert result["keeper_file_id"] == "manifest-a"
    assert drive.trashed == ["manifest-b"]
    assert result["data_files_touched"] is False
    assert result["remaining_duplicate_groups"] == 0
    assert drive.files["data-b"]["trashed"] is False


@pytest.mark.asyncio
async def test_resolve_refuses_keeper_and_unknown_ids():
    drive = FakeDrive()
    report = await repair.diagnose(drive)
    with pytest.raises(HistoryImportError, match="earliest publication"):
        repair.plan_trash(report, trash_file_id="manifest-a")
    with pytest.raises(HistoryImportError, match="not part of any duplicate"):
        repair.plan_trash(report, trash_file_id="nope")


@pytest.mark.asyncio
async def test_resolve_refuses_when_content_diverges():
    drive = FakeDrive(close_b_second="999")
    report = await repair.diagnose(drive)
    group = report["duplicate_groups"][0]
    assert group["all_members_verified"] is True
    assert group["content_identical_across_group"] is False
    with pytest.raises(HistoryImportError, match="content diverges"):
        repair.plan_trash(report, trash_file_id="manifest-b")
    assert drive.trashed == []


def test_field_differences_pinpoint_the_diverging_field():
    left = repair.candle_signatures(_rows("2023-05-01T00:00:00+00:00"))
    changed = repair.candle_signatures(
        _rows("2023-06-01T00:00:00+00:00", close_b="999"))
    result = repair.compare_signatures(left, changed)
    assert result["content_identical"] is False
    assert result["differing_count"] == 1
    assert result["field_differences_at_first_difference"] == {
        "close": ['"100"', '"999"'],
    }


@pytest.mark.asyncio
async def test_unprovenanced_path_trashes_only_the_unprovenanced_copy():
    drive = FakeDrive(second_provenanced=False)
    report = await repair.diagnose(drive)
    group = report["duplicate_groups"][0]
    members = {m["file_id"]: m for m in group["members"]}
    assert members["manifest-a"]["source_matches_raw_receipt"] is True
    assert members["manifest-b"]["source_matches_raw_receipt"] is False
    assert members["manifest-b"]["manifest_source_archive_sha256"] is None
    assert members["manifest-b"]["manifest_generic_source_sha256"] == RAW_SHA
    # The strict path still refuses: provenance is incomplete.
    with pytest.raises(HistoryImportError, match="failed verification"):
        repair.plan_trash(report, trash_file_id="manifest-b")
    # The provenanced keeper can never be the target on this path.
    with pytest.raises(HistoryImportError, match="not disproven"):
        repair.plan_trash_unprovenanced(report, trash_file_id="manifest-a")
    result = await repair.resolve_unprovenanced(
        drive, trash_file_id="manifest-b")
    assert result["action"] == "trashed_unprovenanced_duplicate_manifest"
    assert result["keeper_file_id"] == "manifest-a"
    assert drive.trashed == ["manifest-b"]
    assert result["remaining_duplicate_groups"] == 0
