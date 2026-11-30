"""Manifest lookups must ignore untagged same-name Drive siblings.

RIVAL-8C: ``_download_manifest`` and ``verify_month`` queried Drive by
exact name with no ``rival_kind`` filter, while ``list_names`` filters on
``appProperties rival_kind='manifest'``. Same-name files uploaded without
that tag (one untagged sibling per tagged manifest for thousands of
candidate months) made the exact-one count check return 2 and raise
``HistoryImportError: missing, duplicated or unbounded manifest`` on
every candidate-import cycle, deferring those candidates forever.

The fake Drive below honours the query's appProperties filter exactly
like the real API: a query carrying the rival_kind filter only returns
tagged files; a query without it returns every same-name file. True
duplicates among tagged manifests must still raise (fail-closed).
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.history_byte_audit import verify_month
from parlay_bot.research.source_manifests import _download_manifest

NAME = "BTCUSDT-5m-2020-01--5df4b05e8111250b.manifest.json"
FILTER = "appProperties has { key='rival_kind' and value='manifest' }"


class _GetResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class _StreamResponse:
    def __init__(self, content: bytes):
        self.status_code = 200
        self._content = content

    async def aiter_bytes(self):
        yield self._content


class _StreamContext:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


class _Client:
    """Drive files.list honouring the rival_kind appProperties filter."""

    def __init__(self, entries, contents):
        self._entries = entries
        self._contents = contents
        self.queries = []

    async def get(self, url, params=None, headers=None, follow_redirects=False):
        query = (params or {}).get("q", "")
        self.queries.append(query)
        files = self._entries
        if FILTER not in query:
            files = [e for e in files if not e.get("_tagged_only")]
        else:
            files = [e for e in files if e.get("_tagged")]
        files = [
            {k: v for k, v in e.items() if not k.startswith("_")}
            for e in files
        ]
        return _GetResponse({"files": files})

    def stream(self, method, url, params=None, headers=None,
               follow_redirects=False):
        file_id = url.rsplit("/", 1)[-1]
        return _StreamContext(_StreamResponse(self._contents[file_id]))


class _Drive:
    DRIVE_URL = "https://www.googleapis.com/drive/v3"
    folders = SimpleNamespace(manifests="manifests-id", history="history-id")
    _escape_query = staticmethod(lambda value: value)

    def __init__(self, entries, contents):
        self._client = _Client(entries, contents)

    async def _headers(self):
        return {}

    async def _find_batch_object(self, *, parent_id, batch_id, kind):
        return None


def _tagged(file_id: str, content: bytes) -> dict:
    return {
        "id": file_id, "name": NAME, "size": str(len(content)),
        "parents": ["manifests-id"], "trashed": False,
        "appProperties": {
            "rival_kind": "manifest",
            "rival_sha256": hashlib.sha256(content).hexdigest(),
        },
        "_tagged": True,
    }


def _untagged(file_id: str) -> dict:
    return {
        "id": file_id, "name": NAME, "size": "10",
        "parents": ["manifests-id"], "trashed": False,
        "appProperties": {},
        "_tagged": False, "_tagged_only": False,
    }


def _manifest_info() -> bytes:
    return json.dumps({"venue": "binance", "contract": "BTCUSDT"}).encode()


async def test_download_manifest_ignores_untagged_sibling():
    content = _manifest_info()
    drive = _Drive(
        [_tagged("tagged-1", content), _untagged("sibling-1")],
        {"tagged-1": content},
    )
    info = await _download_manifest(drive, name=NAME)
    assert info == {"venue": "binance", "contract": "BTCUSDT"}
    assert FILTER in drive._client.queries[0]


async def test_download_manifest_two_tagged_duplicates_still_raise():
    content = _manifest_info()
    drive = _Drive(
        [_tagged("tagged-1", content), _tagged("tagged-2", content)],
        {"tagged-1": content, "tagged-2": content},
    )
    with pytest.raises(HistoryImportError, match="duplicated"):
        await _download_manifest(drive, name=NAME)


def _audit_manifest() -> bytes:
    return json.dumps({
        "schema_version": "rival-research-history-v1",
        "source": "binance_um_klines",
        "venue": "binance",
        "contract": "BTCUSDT",
        "interval_minutes": 5,
        "checksum_verified": True,
        "source_url": (
            "https://data.binance.vision/data/futures/um/monthly/klines/"
            "BTCUSDT/5m/BTCUSDT-5m-2020-01.zip"
        ),
        "file": "BTCUSDT-5m-2020-01--5df4b05e8111250b.ndjson",
        "data_sha256": "a" * 64,
    }).encode()


async def test_verify_month_ignores_untagged_sibling(tmp_path):
    content = _audit_manifest()
    drive = _Drive(
        [_tagged("tagged-1", content), _untagged("sibling-1")],
        {"tagged-1": content},
    )
    # The tagged manifest is selected, downloaded and parsed; the audit
    # then stops at the (fake) missing history object -- proof the
    # manifest count check no longer raises on the untagged sibling.
    with pytest.raises(
        HistoryImportError, match="remote historical candle original missing",
    ):
        await verify_month(drive, name=NAME, root=tmp_path)
    assert FILTER in drive._client.queries[0]


async def test_verify_month_two_tagged_duplicates_still_raise(tmp_path):
    content = _audit_manifest()
    drive = _Drive(
        [_tagged("tagged-1", content), _tagged("tagged-2", content)],
        {"tagged-1": content, "tagged-2": content},
    )
    with pytest.raises(HistoryImportError, match="duplicated"):
        await verify_month(drive, name=NAME, root=tmp_path)
