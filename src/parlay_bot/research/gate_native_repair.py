"""Diagnose and repair duplicate Gate normalized native month manifests.

The scheduled Gate archival job refuses to run while two manifests in the
private Drive normalize to the same (asset, month): the inventory guard in
``gate_archive_backfill.listed_native_months`` is doing its job, because two
different normalized snapshots claim one month and neither may be silently
preferred. This tool is the deliberate, evidence-first way out:

- ``diagnose`` lists every native Gate manifest, groups duplicates, and for
  each member downloads the manifest and its normalized data file, verifies
  the data bytes against the manifest's own SHA-256, cross-checks the source
  archive SHA against the immutable raw Drive receipt, and compares the
  candle content of the group members field-by-field (ignoring only the
  ``first_observed_at`` publication stamp, the one field that legitimately
  differs between two publications of the same source month).
- ``resolve`` trashes exactly one manifest file — never a data file, never
  the earliest publication — and only when the whole group is verified and
  the candle content is identical across the group. Drive trash is
  recoverable for 30 days and trashed files are invisible to the inventory
  guard, so the repair is reversible and the guard itself is never loosened.
  Any group whose content actually diverges is reported, never auto-repaired:
  choosing between two different datasets is a human decision.

Nothing here approves native ML, future performance or real executions.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx

from parlay_bot.archive.drive import DriveArchiveError
from parlay_bot.archive.models import DriveObject
from parlay_bot.config import Settings
from parlay_bot.research.free_history import HistoryImportError
from parlay_bot.research.gate_archive_backfill import listed_archives
from parlay_bot.research.publish import _drive

MAX_PAGES = 20
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_DATA_BYTES = 32 * 1024 * 1024
NATIVE_NAME = re.compile(
    r"gate-(BTC|ETH|SOL|XRP)_USDT-USDT-5m-"
    r"(20\d{2}-(?:0[1-9]|1[0-2]))--([0-9a-f]{16})\.manifest\.json"
)
IGNORED_ROW_FIELDS = frozenset({"first_observed_at"})


async def _download_bytes(drive, *, file_id: str, max_bytes: int) -> bytes:
    """Bounded Drive media download in the client's own style."""
    if not file_id or any(
        char not in
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
        for char in file_id
    ):
        raise HistoryImportError("invalid Drive file id for repair download")
    headers = await drive._headers()
    chunks: list[bytes] = []
    size = 0
    async with drive._client.stream(
        "GET", f"{drive.DRIVE_URL}/files/{file_id}",
        params={"alt": "media"}, headers=headers, follow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise HistoryImportError(
                f"repair download failed HTTP {response.status_code}"
            )
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise HistoryImportError("repair download exceeds byte bound")
            chunks.append(chunk)
    return b"".join(chunks)


async def list_native_entries(drive) -> list[dict]:
    """Every native Gate manifest entry, duplicates included, never raising
    on a duplicate — this listing exists to see what the guard refuses."""
    await drive._verify_folder_boundary()
    folder = drive.folders.manifests
    query = (
        f"'{drive._escape_query(folder)}' in parents and trashed = false "
        "and name contains 'gate-' "
        "and appProperties has { key='rival_kind' and value='manifest' }"
    )
    entries: list[dict] = []
    page_token: str | None = None
    for _ in range(MAX_PAGES):
        params = {
            "q": query, "spaces": "drive", "pageSize": 1000,
            "fields": ("nextPageToken,files(id,name,createdTime,size,"
                       "md5Checksum,parents,appProperties,trashed)"),
        }
        if page_token:
            params["pageToken"] = page_token
        response = await drive._client.get(
            f"{drive.DRIVE_URL}/files", params=params,
            headers=await drive._headers(),
        )
        if response.status_code != 200:
            raise HistoryImportError("Gate native repair inventory unavailable")
        data = response.json()
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list) or len(files) > 1000:
            raise HistoryImportError("invalid Gate native repair inventory")
        for item in files:
            if (not isinstance(item, dict) or item.get("trashed")
                or folder not in (item.get("parents") or [])
                or (item.get("appProperties") or {}).get("rival_kind")
                    != "manifest"):
                raise HistoryImportError("untrusted Gate native repair listing")
            match = NATIVE_NAME.fullmatch(item.get("name", ""))
            if not match:
                continue
            file_id = item.get("id")
            if not isinstance(file_id, str) or not file_id:
                raise HistoryImportError("native manifest missing Drive id")
            size = item.get("size")
            entries.append({
                "file_id": file_id,
                "name": item["name"],
                "asset": match[1],
                "month": match[2],
                "sha16": match[3],
                "created_time": item.get("createdTime"),
                "size_bytes": int(size) if size is not None else None,
                "md5": item.get("md5Checksum"),
            })
        page_token = data.get("nextPageToken")
        if page_token is None:
            return entries
        if not isinstance(page_token, str) or not page_token:
            raise HistoryImportError("malformed Gate native repair page token")
    raise HistoryImportError("Gate native repair inventory exceeds pages")


def duplicate_groups(entries: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """Group manifest entries by (asset, month); keep only true duplicates
    (same month claimed by more than one distinct content SHA)."""
    grouped: dict[tuple[str, str], list[dict]] = {}
    for entry in entries:
        grouped.setdefault((entry["asset"], entry["month"]), []).append(entry)
    return {
        key: sorted(members, key=lambda e: (e["created_time"] or "", e["name"]))
        for key, members in grouped.items()
        if len({m["sha16"] for m in members}) > 1
    }


async def _find_history_entry(drive, *, name: str) -> dict | None:
    """Locate one normalized data file in the history folder by exact name."""
    await drive._verify_folder_boundary()
    folder = drive.folders.history
    query = (
        f"'{drive._escape_query(folder)}' in parents and trashed = false "
        f"and name = '{drive._escape_query(name)}'"
    )
    response = await drive._client.get(
        f"{drive.DRIVE_URL}/files",
        params={
            "q": query, "spaces": "drive", "pageSize": 10,
            "fields": "files(id,name,size,md5Checksum,parents,trashed)",
        },
        headers=await drive._headers(),
    )
    if response.status_code != 200:
        raise HistoryImportError("Gate native repair history lookup failed")
    data = response.json()
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or len(files) > 1:
        raise HistoryImportError("ambiguous Gate native data file lookup")
    if not files:
        return None
    item = files[0]
    if (not isinstance(item, dict) or item.get("trashed")
            or folder not in (item.get("parents") or [])):
        raise HistoryImportError("untrusted Gate native data file listing")
    size = item.get("size")
    return {
        "file_id": item["id"], "name": item["name"],
        "size_bytes": int(size) if size is not None else None,
        "md5": item.get("md5Checksum"),
    }


def candle_signatures(payload: bytes) -> dict[str, tuple]:
    """Map opened_at -> comparable row content, ignoring only the
    publication stamp that legitimately differs between publications."""
    signatures: dict[str, tuple] = {}
    for line in payload.decode("utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or "opened_at" not in row:
            raise HistoryImportError("native data row missing opened_at")
        comparable = tuple(
            (key, json.dumps(row[key], sort_keys=True))
            for key in sorted(row) if key not in IGNORED_ROW_FIELDS
        )
        stamp = str(row["opened_at"])
        if stamp in signatures:
            raise HistoryImportError("native data repeats an opened_at stamp")
        signatures[stamp] = comparable
    if not signatures:
        raise HistoryImportError("native data file holds no rows")
    return signatures


def compare_signatures(
    left: dict[str, tuple], right: dict[str, tuple],
) -> dict:
    only_left = sorted(set(left) - set(right))
    only_right = sorted(set(right) - set(left))
    differing = sorted(
        stamp for stamp in set(left) & set(right)
        if left[stamp] != right[stamp]
    )
    field_differences: dict[str, list] = {}
    if differing:
        first = differing[0]
        left_fields = dict(left[first])
        right_fields = dict(right[first])
        for key in sorted(set(left_fields) | set(right_fields)):
            if left_fields.get(key) != right_fields.get(key):
                field_differences[key] = [
                    left_fields.get(key), right_fields.get(key)]
    return {
        "rows_left": len(left), "rows_right": len(right),
        "only_in_left": only_left[:8], "only_in_right": only_right[:8],
        "differing_timestamps": differing[:8],
        "differing_count": len(differing),
        "first_differing_timestamp": differing[0] if differing else None,
        "field_differences_at_first_difference": field_differences,
        "content_identical": not only_left and not only_right and not differing,
    }


async def _verify_member(drive, entry: dict, *, raw_existing: dict) -> dict:
    """Download one manifest and its data file; verify the full SHA chain."""
    member = dict(entry)
    payload = await _download_bytes(
        drive, file_id=entry["file_id"], max_bytes=MAX_MANIFEST_BYTES,
    )
    if entry["size_bytes"] is not None and len(payload) != entry["size_bytes"]:
        raise HistoryImportError("manifest download size mismatch")
    if entry["md5"] is not None and (
        hashlib.md5(payload, usedforsecurity=False).hexdigest().casefold()
        != entry["md5"].casefold()
    ):
        raise HistoryImportError("manifest download MD5 mismatch")
    manifest = json.loads(payload.decode("utf-8"))
    if not isinstance(manifest, dict):
        raise HistoryImportError("native manifest is not a JSON object")
    data_sha = manifest.get("data_sha256")
    data_name = manifest.get("file")
    source_sha = manifest.get("source_archive_sha256")
    if (not isinstance(data_sha, str) or len(data_sha) != 64
            or not isinstance(data_name, str)
            or not data_name.endswith(".ndjson")):
        raise HistoryImportError("native manifest lacks data identity")
    member.update({
        "manifest_records": manifest.get("records"),
        "manifest_data_sha256": data_sha,
        "manifest_data_file": data_name,
        "manifest_source_archive_sha256": source_sha,
        "manifest_generic_source_sha256": manifest.get("source_sha256"),
        "manifest_schema_version": manifest.get("schema_version"),
        "manifest_api_recovered_count": manifest.get(
            "source_api_recovered_count"),
    })
    raw_sha16 = raw_existing.get(
        (entry["asset"], "candlesticks_5m", entry["month"]))
    member["raw_receipt_sha16"] = raw_sha16
    member["source_matches_raw_receipt"] = (
        isinstance(source_sha, str) and raw_sha16 is not None
        and source_sha[:16] == raw_sha16
    )
    history = await _find_history_entry(drive, name=data_name)
    member["data_file_found"] = history is not None
    if history is None:
        member["data_sha256_verified"] = False
        member["_signatures"] = None
        return member
    data_payload = await _download_bytes(
        drive, file_id=history["file_id"], max_bytes=MAX_DATA_BYTES,
    )
    if (history["size_bytes"] is not None
            and len(data_payload) != history["size_bytes"]):
        raise HistoryImportError("native data download size mismatch")
    if history["md5"] is not None and (
        hashlib.md5(data_payload, usedforsecurity=False).hexdigest().casefold()
        != history["md5"].casefold()
    ):
        raise HistoryImportError("native data download MD5 mismatch")
    member["data_sha256_verified"] = (
        hashlib.sha256(data_payload).hexdigest() == data_sha
    )
    member["_signatures"] = (
        candle_signatures(data_payload) if member["data_sha256_verified"]
        else None
    )
    return member


async def diagnose(drive) -> dict:
    """Full duplicate inventory with per-manifest verification evidence."""
    entries = await list_native_entries(drive)
    groups = duplicate_groups(entries)
    raw_existing = await listed_archives(drive)
    report_groups = []
    for (asset, month), members in sorted(groups.items()):
        verified = []
        for entry in members:
            try:
                verified.append(await _verify_member(
                    drive, entry, raw_existing=raw_existing))
            except (HistoryImportError, DriveArchiveError, httpx.HTTPError,
                    ValueError, KeyError) as exc:
                failed = dict(entry)
                failed["verification_error"] = str(exc)[:240]
                failed["_signatures"] = None
                verified.append(failed)
        comparisons = []
        signatures = [m.get("_signatures") for m in verified]
        for idx in range(len(verified) - 1):
            if signatures[idx] is None or signatures[idx + 1] is None:
                comparisons.append({
                    "pair": [verified[idx]["sha16"],
                             verified[idx + 1]["sha16"]],
                    "content_identical": None,
                    "reason": "a member failed verification",
                })
            else:
                result = compare_signatures(
                    signatures[idx], signatures[idx + 1])
                result["pair"] = [verified[idx]["sha16"],
                                  verified[idx + 1]["sha16"]]
                comparisons.append(result)
        for member in verified:
            member.pop("_signatures", None)
        report_groups.append({
            "asset": asset, "month": month, "members": verified,
            "comparisons": comparisons,
            "content_identical_across_group": (
                bool(comparisons)
                and all(c["content_identical"] is True for c in comparisons)
            ),
            "all_members_verified": all(
                m.get("data_sha256_verified") is True
                and m.get("source_matches_raw_receipt") is True
                for m in verified
            ),
        })
    return {
        "schema_version": "rival-gate-native-repair-v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "native_manifests_listed": len(entries),
        "duplicate_groups": report_groups,
        "duplicate_group_count": len(report_groups),
        "model_approved": False,
    }


def plan_trash(report: dict, *, trash_file_id: str) -> dict:
    """Validate a resolve request against a fresh diagnosis. Returns the
    group and member to trash, or raises with the refusal reason."""
    for group in report["duplicate_groups"]:
        for member in group["members"]:
            if member["file_id"] != trash_file_id:
                continue
            if not group["all_members_verified"]:
                raise HistoryImportError(
                    "refusing to repair: a group member failed verification"
                )
            if not group["content_identical_across_group"]:
                raise HistoryImportError(
                    "refusing to repair: group candle content diverges — "
                    "choosing a dataset is a human decision"
                )
            keeper = group["members"][0]
            if keeper["file_id"] == trash_file_id:
                raise HistoryImportError(
                    "refusing to trash the earliest publication (the keeper)"
                )
            return {"group": group, "member": member, "keeper": keeper}
    raise HistoryImportError(
        "target manifest is not part of any duplicate group"
    )


async def resolve(drive, *, trash_file_id: str) -> dict:
    """Trash one duplicate manifest after a fresh, fully verified diagnosis,
    then re-list to prove the duplicate is gone."""
    report = await diagnose(drive)
    plan = plan_trash(report, trash_file_id=trash_file_id)
    member = plan["member"]
    obj = DriveObject(
        file_id=member["file_id"], name=member["name"],
        size_bytes=member["size_bytes"], md5=member["md5"],
        parents=(drive.folders.manifests,),
    )
    await drive._trash_file(obj)
    entries = await list_native_entries(drive)
    remaining = duplicate_groups(entries)
    key = (plan["group"]["asset"], plan["group"]["month"])
    if key in remaining:
        raise HistoryImportError(
            "duplicate still present after trash — repair incomplete"
        )
    return {
        "schema_version": "rival-gate-native-repair-v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "action": "trashed_duplicate_manifest",
        "asset": key[0], "month": key[1],
        "trashed_file_id": trash_file_id,
        "trashed_name": member["name"],
        "keeper_file_id": plan["keeper"]["file_id"],
        "keeper_name": plan["keeper"]["name"],
        "trash_recoverable_days": 30,
        "data_files_touched": False,
        "remaining_duplicate_groups": len(remaining),
        "model_approved": False,
    }


def plan_trash_unprovenanced(report: dict, *, trash_file_id: str) -> dict:
    """Validate the narrower repair: trash a duplicate manifest that cannot
    prove its source, while a verified sibling stays as the keeper.

    The target must fail source provenance (its declared source archive SHA
    is missing or does not match the immutable raw Drive receipt) while its
    own data bytes still verify against its own manifest — we know exactly
    what it is, it just cannot prove where it came from. At least one other
    group member must fully verify (data SHA + source match); that member
    is the keeper and can never be the target. Content divergence between
    the copies is expected on this path and is reported, not hidden: the
    unprovenanced copy is removed because it is unverifiable, never because
    its candles were preferred or dispreferred.
    """
    for group in report["duplicate_groups"]:
        for member in group["members"]:
            if member["file_id"] != trash_file_id:
                continue
            if member.get("source_matches_raw_receipt") is not False:
                raise HistoryImportError(
                    "refusing: target manifest's source provenance is not "
                    "disproven — it matches the raw receipt or was never "
                    "checked"
                )
            if member.get("data_sha256_verified") is not True:
                raise HistoryImportError(
                    "refusing: target manifest's own data does not verify, "
                    "so its identity is unproven"
                )
            keepers = [
                m for m in group["members"]
                if m["file_id"] != trash_file_id
                and m.get("data_sha256_verified") is True
                and m.get("source_matches_raw_receipt") is True
            ]
            if not keepers:
                raise HistoryImportError(
                    "refusing: no fully verified sibling manifest to keep"
                )
            return {"group": group, "member": member, "keeper": keepers[0]}
    raise HistoryImportError(
        "target manifest is not part of any duplicate group"
    )


async def resolve_unprovenanced(drive, *, trash_file_id: str) -> dict:
    """Trash one unprovenanced duplicate manifest after a fresh diagnosis,
    then re-list to prove the duplicate is gone."""
    report = await diagnose(drive)
    plan = plan_trash_unprovenanced(report, trash_file_id=trash_file_id)
    member = plan["member"]
    obj = DriveObject(
        file_id=member["file_id"], name=member["name"],
        size_bytes=member["size_bytes"], md5=member["md5"],
        parents=(drive.folders.manifests,),
    )
    await drive._trash_file(obj)
    entries = await list_native_entries(drive)
    remaining = duplicate_groups(entries)
    key = (plan["group"]["asset"], plan["group"]["month"])
    if key in remaining:
        raise HistoryImportError(
            "duplicate still present after trash — repair incomplete"
        )
    return {
        "schema_version": "rival-gate-native-repair-v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "action": "trashed_unprovenanced_duplicate_manifest",
        "asset": key[0], "month": key[1],
        "trashed_file_id": trash_file_id,
        "trashed_name": member["name"],
        "trashed_source_archive_sha256": member.get(
            "manifest_source_archive_sha256"),
        "keeper_file_id": plan["keeper"]["file_id"],
        "keeper_name": plan["keeper"]["name"],
        "keeper_source_archive_sha256": plan["keeper"].get(
            "manifest_source_archive_sha256"),
        "trash_recoverable_days": 30,
        "data_files_touched": False,
        "remaining_duplicate_groups": len(remaining),
        "model_approved": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Diagnose or repair duplicate Gate native month manifests")
    parser.add_argument(
        "--mode",
        choices=("diagnose", "resolve", "resolve-unprovenanced"),
        default="diagnose")
    parser.add_argument("--trash-manifest-id", default="")
    parser.add_argument(
        "--out", type=Path,
        default=Path("data/native-reports/gate-native-repair.json"))
    args = parser.parse_args(argv)
    try:
        drive = _drive(Settings())

        async def worker():
            try:
                if args.mode in ("resolve", "resolve-unprovenanced"):
                    if not args.trash_manifest_id:
                        raise HistoryImportError(
                            "resolve modes require --trash-manifest-id")
                    if args.mode == "resolve":
                        return await resolve(
                            drive, trash_file_id=args.trash_manifest_id)
                    return await resolve_unprovenanced(
                        drive, trash_file_id=args.trash_manifest_id)
                return await diagnose(drive)
            finally:
                await drive.aclose()

        data = asyncio.run(worker())
    except (HistoryImportError, DriveArchiveError, httpx.HTTPError,
            RuntimeError, ValueError, OSError) as exc:
        parser.exit(2, f"Gate native repair blocked: {exc}\n")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(data, indent=2, sort_keys=True))
    if args.mode == "diagnose" and data["duplicate_group_count"]:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
