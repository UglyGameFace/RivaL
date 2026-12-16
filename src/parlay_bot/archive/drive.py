from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from parlay_bot.archive.models import ArchiveArtifact, DriveObject

_LOG = logging.getLogger(__name__)


TRANSIENT_UPLOAD_STATUSES = frozenset({500, 502, 503, 504})
MAX_TRANSIENT_UPLOAD_RETRIES = 5
MAX_RESEARCH_DOCUMENT_BYTES = 2_200_000


class DriveArchiveError(RuntimeError):
    """RivaL cold-archive Drive operation failed safely."""


@dataclass(frozen=True)
class DriveArchiveFolders:
    root: str
    history: str
    manifests: str
    staging: str
    models: str | None = None
    reports: str | None = None

    def __post_init__(self) -> None:
        values = (self.root, self.history, self.manifests, self.staging)
        extra = tuple(v for v in (self.models, self.reports) if v is not None)
        if any(not value.strip() for value in (*values, *extra)):
            raise ValueError("all RivaL Drive archive folder IDs are required")
        if len({*values, *extra}) != len(values) + len(extra):
            raise ValueError("RivaL Drive archive folder IDs must be distinct")


class GoogleDriveArchiveClient:
    """Narrow Drive client with no root listing and no arbitrary delete/update surface."""

    TOKEN_URL = "https://oauth2.googleapis.com/token"
    DRIVE_URL = "https://www.googleapis.com/drive/v3"
    UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        folders: DriveArchiveFolders,
        client: httpx.AsyncClient | None = None,
        chunk_size_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        if not client_id or not client_secret or not refresh_token:
            raise ValueError("Google OAuth client ID, secret, and refresh token are required")
        if chunk_size_bytes <= 0 or chunk_size_bytes % (256 * 1024) != 0:
            raise ValueError("Drive chunk size must be a positive multiple of 256 KiB")

        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self.folders = folders
        self._chunk_size = chunk_size_bytes
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(60.0))
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._boundary_lock = asyncio.Lock()
        self._boundary_verified = False

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _access_token(self) -> str:
        if self._token is not None and time.monotonic() < self._token_expires_at - 60:
            return self._token

        async with self._token_lock:
            if self._token is not None and time.monotonic() < self._token_expires_at - 60:
                return self._token

            response = await self._client.post(
                self.TOKEN_URL,
                data={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": self._refresh_token,
                    "grant_type": "refresh_token",
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if response.status_code >= 400:
                # Google's error code (never the token) says what to fix:
                # invalid_grant = the refresh token was revoked or expired
                # and must be re-issued; invalid_client = wrong client ID/secret.
                reason = ""
                try:
                    body = response.json()
                    if isinstance(body, dict) and isinstance(body.get("error"), str):
                        reason = f" ({body['error'][:40]})"
                    if isinstance(body, dict) and isinstance(
                        body.get("error_description"), str
                    ):
                        reason += f": {body['error_description'][:200]}"
                except ValueError:
                    pass
                raise DriveArchiveError(
                    f"Google OAuth refresh failed with {response.status_code}{reason}"
                )
            payload = response.json()
            if not isinstance(payload, dict) or not payload.get("access_token"):
                raise DriveArchiveError("Google OAuth refresh returned no access token")

            self._token = str(payload["access_token"])
            try:
                expires_in = max(int(payload.get("expires_in", 3600)), 120)
            except (TypeError, ValueError):
                expires_in = 3600
            self._token_expires_at = time.monotonic() + expires_in
            return self._token

    async def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self._access_token()}"}

    async def storage_quota(self) -> tuple[int, int | None] | None:
        """Account storage as (used bytes, limit bytes or None if unlimited).

        Returns None when Drive does not report it, so callers can fail open
        on an unreadable quota but still stop before a known-full account.
        """
        try:
            response = await self._client.get(
                f"{self.DRIVE_URL}/about",
                params={"fields": "storageQuota(limit,usage)"},
                headers=await self._headers(),
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            quota = response.json().get("storageQuota") or {}
            used = int(quota["usage"])
            limit = int(quota["limit"]) if quota.get("limit") else None
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        if used < 0 or (limit is not None and limit <= 0):
            return None
        return used, limit

    @staticmethod
    def _escape_query(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    @staticmethod
    def _object(payload: dict[str, Any]) -> DriveObject:
        file_id = payload.get("id")
        name = payload.get("name")
        if not file_id or not name:
            raise DriveArchiveError("Google Drive response is missing file identity")

        size: int | None = None
        if payload.get("size") is not None:
            try:
                size = int(payload["size"])
            except (TypeError, ValueError) as exc:
                raise DriveArchiveError("Google Drive returned an invalid file size") from exc

        parents = payload.get("parents") or []
        if not isinstance(parents, list):
            raise DriveArchiveError("Google Drive returned invalid parent metadata")

        return DriveObject(
            file_id=str(file_id),
            name=str(name),
            size_bytes=size,
            md5=str(payload["md5Checksum"]) if payload.get("md5Checksum") else None,
            parents=tuple(str(item) for item in parents),
        )


    async def _verify_folder_boundary(self) -> None:
        """Prove configured archive folders are direct children of the configured RivaL root."""

        if self._boundary_verified:
            return

        async with self._boundary_lock:
            if self._boundary_verified:
                return

            headers = await self._headers()

            async def folder_metadata(folder_id: str, role: str) -> dict[str, Any]:
                response = await self._client.get(
                    f"{self.DRIVE_URL}/files/{folder_id}",
                    params={"fields": "id,name,mimeType,parents,trashed"},
                    headers=headers,
                )
                if response.status_code >= 400:
                    raise DriveArchiveError(
                        f"Google Drive folder verification failed for {role} with {response.status_code}"
                    )
                payload = response.json()
                if not isinstance(payload, dict):
                    raise DriveArchiveError(
                        f"Google Drive {role} folder verification returned invalid metadata"
                    )
                if payload.get("trashed") is True:
                    raise DriveArchiveError(f"Configured RivaL Drive {role} folder is trashed")
                if payload.get("mimeType") != "application/vnd.google-apps.folder":
                    raise DriveArchiveError(
                        f"Configured RivaL Drive {role} boundary ID is not a folder"
                    )
                if str(payload.get("id") or "") != folder_id:
                    raise DriveArchiveError(
                        f"Google Drive {role} folder verification returned unexpected identity"
                    )
                return payload

            root = await folder_metadata(self.folders.root, "root")
            root_parents = root.get("parents") or []
            if not isinstance(root_parents, list):
                raise DriveArchiveError("RivaL Drive root returned invalid parent metadata")

            for role, child_id in (
                ("history", self.folders.history),
                ("manifests", self.folders.manifests),
                ("staging", self.folders.staging),
                *((role, value) for role, value in (("models", self.folders.models), ("reports", self.folders.reports)) if value),
            ):
                child = await folder_metadata(child_id, role)
                parents = child.get("parents") or []
                if not isinstance(parents, list) or self.folders.root not in {
                    str(item) for item in parents
                }:
                    raise DriveArchiveError(
                        f"Configured {role} archive folder is outside the RivaL Data Warehouse root"
                    )

            self._boundary_verified = True

    async def _find_batch_object(
        self,
        *,
        parent_id: str,
        batch_id: str,
        kind: str,
        expected_artifact: ArchiveArtifact | None = None,
    ) -> DriveObject | None:
        allowed = {
            self.folders.history,
            self.folders.manifests,
            self.folders.staging,
            self.folders.models,
            self.folders.reports,
        }
        if parent_id not in allowed:
            raise DriveArchiveError("Drive search attempted outside the RivaL archive boundary")

        query = (
            f"'{self._escape_query(parent_id)}' in parents and trashed = false "
            f"and appProperties has {{ key='rival_batch_id' and "
            f"value='{self._escape_query(batch_id)}' }} "
            f"and appProperties has {{ key='rival_kind' and "
            f"value='{self._escape_query(kind)}' }}"
        )
        response = await self._client.get(
            f"{self.DRIVE_URL}/files",
            params={
                "q": query,
                "spaces": "drive",
                "pageSize": 10,
                "fields": "nextPageToken,files(id,name,size,md5Checksum,parents)",
            },
            headers=await self._headers(),
        )
        if response.status_code >= 400:
            raise DriveArchiveError(
                f"Google Drive bounded search failed with {response.status_code}"
            )

        payload = response.json()
        files = payload.get("files") if isinstance(payload, dict) else None
        if not isinstance(files, list):
            raise DriveArchiveError("Google Drive bounded search returned invalid data")
        if payload.get("nextPageToken"):
            raise DriveArchiveError("Ambiguous Drive batch search pagination")
        if len(files) > 1:
            # A previous interrupted upload may have created identical,
            # immutable model/research report copies. Accept one only when
            # *every* copy is in the correct folder and the complete remote
            # bytes independently match the expected SHA-256. Never delete.
            if kind not in {"model", "report"} or expected_artifact is None:
                raise DriveArchiveError(
                    f"Multiple Drive objects exist for RivaL batch {batch_id}/{kind}"
                )
            candidates = []
            for row in files:
                if not isinstance(row, dict):
                    raise DriveArchiveError("Invalid duplicate Drive object")
                obj = self._object(row)
                if parent_id not in obj.parents:
                    raise DriveArchiveError("Duplicate Drive object escaped warehouse")
                self._verify_artifact(obj, expected_artifact)
                await self.verify_downloaded_artifact(
                    file_id=obj.file_id, parent_id=parent_id,
                    artifact=expected_artifact,
                )
                candidates.append(obj)
            return min(candidates, key=lambda item: item.file_id)
        if not files:
            return None
        if not isinstance(files[0], dict):
            raise DriveArchiveError("Google Drive returned invalid file metadata")
        result = self._object(files[0])
        if parent_id not in result.parents:
            raise DriveArchiveError("Drive search result escaped its expected parent")
        return result

    @staticmethod
    def _verify_artifact(obj: DriveObject, artifact: ArchiveArtifact) -> None:
        if obj.size_bytes != artifact.size_bytes:
            raise DriveArchiveError(
                f"Drive size mismatch for {artifact.file_name}: "
                f"local={artifact.size_bytes}, remote={obj.size_bytes}"
            )
        if obj.md5 is None or obj.md5.casefold() != artifact.md5.casefold():
            raise DriveArchiveError(
                f"Drive checksum mismatch for {artifact.file_name}"
            )

    async def _trash_file(self, obj: DriveObject) -> None:
        """Move a divergent remote object to Drive trash (recoverable).

        Trash is not delete: the object stays recoverable for 30 days,
        and the bounded search already filters trashed files, so a
        trashed object can never be found again by _find_batch_object.
        """
        if not obj.file_id or any(
            char not in
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
            for char in obj.file_id
        ):
            raise DriveArchiveError("refusing to trash a Drive object with an invalid id")
        response = await self._client.patch(
            f"{self.DRIVE_URL}/files/{obj.file_id}",
            params={"fields": "id,trashed"},
            json={"trashed": True},
            headers=await self._headers(),
        )
        if response.status_code != 200:
            raise DriveArchiveError(
                f"Drive trash failed with {response.status_code}"
            )
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("trashed") is not True:
            raise DriveArchiveError("Drive trash was not confirmed")

    async def _upload_resumable(
        self,
        *,
        artifact: ArchiveArtifact,
        parent_id: str,
        batch_id: str,
        kind: str,
        mime_type: str,
    ) -> DriveObject:
        if parent_id not in {self.folders.staging, self.folders.manifests}:
            raise DriveArchiveError("New Drive uploads must target RivaL staging or manifests")

        existing = await self._find_batch_object(
            parent_id=parent_id,
            batch_id=batch_id,
            kind=kind,
        )
        if existing is not None:
            try:
                self._verify_artifact(existing, artifact)
            except DriveArchiveError:
                # Manifests are regenerable indexes, not source data: the
                # local manifest is rebuilt from the same queued batch
                # and history file every cycle, so a divergent remote
                # manifest (e.g. an interrupted cycle uploaded one build
                # and died before mark_complete; the next rebuild carries
                # a new created_at timestamp) must not wedge the batch
                # forever. Trash the divergent remote copy (recoverable,
                # and invisible to future searches) and upload fresh.
                # Immutable artifacts keep failing loudly: a history,
                # model, or report mismatch is genuine divergence.
                if kind != "manifest" or parent_id != self.folders.manifests:
                    raise
                await self._trash_file(existing)
                _LOG.warning(
                    "RivaL manifest mismatch trashed remote file_id=%s "
                    "batch=%s; re-uploading fresh manifest",
                    existing.file_id, batch_id,
                )
            else:
                return existing

        headers = await self._headers()
        headers.update(
            {
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(artifact.size_bytes),
            }
        )
        # A 502 during initiation is NOT a failed source file. No content
        # bytes have been sent yet. Retry only this new-session request within
        # the existing transient budget; the immutable batch lookup above
        # still prevents duplicate committed artifacts. Never retry 4xx auth,
        # permissions or schema errors.
        initiation_retries = 0
        while True:
            try:
                response = await self._client.post(
                    f"{self.UPLOAD_URL}/files",
                    params={
                        "uploadType": "resumable",
                        "fields": "id,name,size,md5Checksum,parents",
                    },
                    json={
                        "name": artifact.file_name,
                        "parents": [parent_id],
                        "appProperties": {
                            "rival_batch_id": batch_id,
                            "rival_kind": kind,
                            "rival_schema_version": str(artifact.schema_version),
                            "rival_sha256": artifact.sha256,
                        },
                    },
                    headers=headers,
                )
            except httpx.TransportError:
                response = None
            if response is not None and response.status_code in {200, 201}:
                break
            code = response.status_code if response is not None else "transport"
            if response is not None and code not in (*TRANSIENT_UPLOAD_STATUSES, 429):
                raise DriveArchiveError(
                    f"Drive resumable upload initiation failed with {code}"
                )
            initiation_retries += 1
            if initiation_retries > MAX_TRANSIENT_UPLOAD_RETRIES:
                raise DriveArchiveError(
                    f"Drive resumable upload initiation recovery budget exhausted ({code})"
                )
            await asyncio.sleep(min(2 ** initiation_retries, 16))

        session_url = response.headers.get("Location")
        if not session_url:
            raise DriveArchiveError("Drive resumable upload returned no session URL")

        offset = 0
        transient_retries = 0
        final_payload: dict[str, Any] | None = None
        with artifact.path.open("rb") as handle:
            while offset < artifact.size_bytes:
                handle.seek(offset)
                chunk = handle.read(
                    min(self._chunk_size, artifact.size_bytes - offset)
                )
                if not chunk:
                    raise DriveArchiveError("Archive file ended before expected size")

                end = offset + len(chunk) - 1
                try:
                    upload = await self._client.put(
                        session_url,
                        content=chunk,
                        headers={
                            "Content-Length": str(len(chunk)),
                            "Content-Range": (
                                f"bytes {offset}-{end}/{artifact.size_bytes}"
                            ),
                        },
                    )
                except httpx.TransportError:
                    # A timed-out PUT may have *fully committed* remotely.
                    # Never resend those bytes until Drive confirms its
                    # authoritative resumable-session offset.
                    upload = None

                if upload is not None and upload.status_code == 308:
                    received = upload.headers.get("Range")
                    if received and "-" in received:
                        try:
                            offset = int(received.rsplit("-", 1)[1]) + 1
                        except ValueError as exc:
                            raise DriveArchiveError(
                                "Drive resumable upload returned invalid Range header"
                            ) from exc
                    else:
                        offset = end + 1
                    if offset < 0 or offset > artifact.size_bytes:
                        raise DriveArchiveError(
                            "Drive resumable upload returned out-of-bounds Range"
                        )
                    continue

                if upload is None or upload.status_code in TRANSIENT_UPLOAD_STATUSES:
                    # Both HTTP 5xx and transport errors have ambiguous commit
                    # state. Query the existing session before any further
                    # source bytes are sent; a 200 response may mean the
                    # *entire* original PUT finished despite its timeout.
                    transient_retries += 1
                    if transient_retries > MAX_TRANSIENT_UPLOAD_RETRIES:
                        raise DriveArchiveError(
                            "Drive resumable upload recovery budget exhausted"
                        )
                    while True:
                        await asyncio.sleep(2 ** transient_retries)
                        try:
                            status = await self._client.put(
                                session_url, content=b"",
                                headers={
                                    "Content-Length": "0",
                                    "Content-Range": f"bytes */{artifact.size_bytes}",
                                },
                            )
                        except httpx.TransportError:
                            status = None
                        if status is None or status.status_code in TRANSIENT_UPLOAD_STATUSES:
                            # An ambiguous status probe cannot authorize a
                            # repeat upload. Retry only the empty probe, within
                            # the same bounded budget.
                            transient_retries += 1
                            if transient_retries > MAX_TRANSIENT_UPLOAD_RETRIES:
                                raise DriveArchiveError(
                                    "Drive resumable status probe recovery budget exhausted"
                                )
                            continue
                        if status.status_code == 308:
                            received = status.headers.get("Range")
                            try:
                                next_offset = (
                                    int(received.rsplit("-", 1)[1]) + 1
                                    if received and "-" in received else 0
                                )
                            except ValueError as exc:
                                raise DriveArchiveError(
                                    "Drive resumable upload returned invalid Range header"
                                ) from exc
                            if not 0 <= next_offset <= artifact.size_bytes:
                                raise DriveArchiveError(
                                    "Drive resumable upload returned out-of-bounds Range"
                                )
                            offset = next_offset
                            break
                        if status.status_code in {200, 201}:
                            upload = status
                            break
                        raise DriveArchiveError(
                            f"Drive resumable upload status failed with {status.status_code}"
                        )
                    if status.status_code == 308:
                        continue

                if upload.status_code not in {200, 201}:
                    raise DriveArchiveError(
                        f"Drive resumable upload failed with {upload.status_code}"
                    )
                parsed = upload.json()
                if not isinstance(parsed, dict):
                    raise DriveArchiveError(
                        "Drive resumable upload returned invalid final metadata"
                    )
                final_payload = parsed
                offset = artifact.size_bytes

        if final_payload is None:
            raise DriveArchiveError("Drive resumable upload finished without metadata")

        result = self._object(final_payload)
        if parent_id not in result.parents:
            raise DriveArchiveError("Uploaded Drive object has unexpected parent")
        self._verify_artifact(result, artifact)
        return result

    async def ensure_history_file(
        self,
        *,
        artifact: ArchiveArtifact,
        batch_id: str,
        mime_type: str = "application/vnd.apache.parquet",
    ) -> DriveObject:
        if mime_type not in {"application/vnd.apache.parquet", "application/x-ndjson", "application/gzip", "application/zip", "application/json", "text/plain"}:
            raise DriveArchiveError("unsupported archive history MIME type")
        await self._verify_folder_boundary()
        existing = await self._find_batch_object(
            parent_id=self.folders.history,
            batch_id=batch_id,
            kind="history",
        )
        if existing is not None:
            self._verify_artifact(existing, artifact)
            return existing

        staged = await self._upload_resumable(
            artifact=artifact,
            parent_id=self.folders.staging,
            batch_id=batch_id,
            kind="history",
            mime_type=mime_type,
        )
        if self.folders.staging not in staged.parents:
            raise DriveArchiveError("History object is not in RivaL staging")

        # A timed-out metadata PATCH may already have moved the ORIGINAL
        # object. The upload itself is SHA-bound and must never be repeated
        # merely because the parent move lost its HTTP response. Reconcile
        # the exact batch + file ID in both allowed folders first.
        for attempt in range(MAX_TRANSIENT_UPLOAD_RETRIES + 1):
            try:
                response = await self._client.patch(
                    f"{self.DRIVE_URL}/files/{staged.file_id}",
                    params={
                        "addParents": self.folders.history,
                        "removeParents": self.folders.staging,
                        "fields": "id,name,size,md5Checksum,parents",
                    },
                    headers=await self._headers(),
                )
            except httpx.TransportError:
                response = None

            if response is not None and response.status_code == 200:
                payload = response.json()
                if not isinstance(payload, dict):
                    raise DriveArchiveError(
                        "Drive history promotion returned invalid metadata"
                    )
                promoted = self._object(payload)
                if (promoted.file_id != staged.file_id
                    or self.folders.history not in promoted.parents
                    or self.folders.staging in promoted.parents):
                    raise DriveArchiveError(
                        "Drive history promotion changed source identity or boundary"
                    )
                self._verify_artifact(promoted, artifact)
                return promoted

            # 404 can occur when a move committed before a stale repeat
            # PATCH. It is NOT proof of success; reconcile the original by
            # its batch and file identity. 4xx auth/permission denials still
            # fail immediately without a new request.
            code = response.status_code if response is not None else None
            if code is not None and code not in {
                404, 429, *TRANSIENT_UPLOAD_STATUSES,
            }:
                raise DriveArchiveError(
                    f"Drive history promotion failed with {code}"
                )

            try:
                promoted = await self._find_batch_object(
                    parent_id=self.folders.history,
                    batch_id=batch_id, kind="history",
                )
                pending = await self._find_batch_object(
                    parent_id=self.folders.staging,
                    batch_id=batch_id, kind="history",
                )
            except httpx.TransportError:
                # A second lost response means remote move state remains
                # unknown. Do not retry or emit request URL/credentials.
                raise DriveArchiveError(
                    "Drive history promotion reconciliation unavailable; original preserved"
                ) from None
            if promoted is not None:
                self._verify_artifact(promoted, artifact)
                if (promoted.file_id != staged.file_id
                    or self.folders.staging in promoted.parents
                    or pending is not None):
                    raise DriveArchiveError(
                        "Drive history promotion has ambiguous source identity"
                    )
                return promoted
            if pending is None:
                raise DriveArchiveError(
                    "Drive history promotion state unknown; original preserved"
                )
            self._verify_artifact(pending, artifact)
            if pending.file_id != staged.file_id:
                raise DriveArchiveError(
                    "Drive history promotion staged source identity changed"
                )
            if attempt == MAX_TRANSIENT_UPLOAD_RETRIES:
                raise DriveArchiveError(
                    "Drive history promotion recovery budget exhausted"
                )
            await asyncio.sleep(min(2 ** (attempt + 1), 16))

        raise DriveArchiveError("Drive history promotion remained unverified")


    async def find_history_file(self, *, batch_id: str) -> DriveObject | None:
        """The history object already stored for ``batch_id``, if any."""
        await self._verify_folder_boundary()
        return await self._find_batch_object(
            parent_id=self.folders.history,
            batch_id=batch_id,
            kind="history",
        )

    async def read_history_file(
        self,
        obj: DriveObject,
        *,
        max_bytes: int = 64 * 1024 * 1024,
    ) -> bytes:
        """Download a stored history object, verifying the served bytes
        against the object's own metadata (size + MD5) before returning
        them. The reconciliation counterpart to
        :meth:`verify_downloaded_artifact`: there the local artifact is
        the truth and the remote bytes must match it; here the stored
        object is the only copy of a backup, so its own metadata is
        the truth the download is checked against."""
        if self.folders.history not in obj.parents:
            raise DriveArchiveError("history read outside the warehouse folder")
        if obj.size_bytes is None or obj.size_bytes <= 0 or obj.size_bytes > max_bytes:
            raise DriveArchiveError("history object size is missing or oversized")
        await self._verify_folder_boundary()
        headers = await self._headers()
        response = await self._client.get(
            f"{self.DRIVE_URL}/files/{obj.file_id}",
            params={"fields": "id,name,size,md5Checksum,parents,trashed"},
            headers=headers, follow_redirects=False,
        )
        if response.status_code != 200:
            raise DriveArchiveError("history metadata inaccessible")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("trashed"):
            raise DriveArchiveError("history object deleted or invalid")
        fresh = self._object(payload)
        if fresh.file_id != obj.file_id or self.folders.history not in fresh.parents:
            raise DriveArchiveError("history object escaped the warehouse folder")
        if fresh.size_bytes != obj.size_bytes or fresh.md5 != obj.md5:
            raise DriveArchiveError("history object changed during reconciliation read")
        chunks: list[bytes] = []
        size = 0
        md5 = hashlib.md5(usedforsecurity=False)
        async with self._client.stream(
            "GET", f"{self.DRIVE_URL}/files/{obj.file_id}",
            params={"alt": "media"}, headers=headers,
            follow_redirects=False,
        ) as downloaded:
            if downloaded.status_code != 200:
                raise DriveArchiveError("history download failed")
            async for chunk in downloaded.aiter_bytes():
                size += len(chunk)
                if size > max_bytes or size > obj.size_bytes:
                    raise DriveArchiveError("history download exceeds recorded size")
                md5.update(chunk)
                chunks.append(chunk)
        if size != obj.size_bytes:
            raise DriveArchiveError("history download size mismatch")
        if obj.md5 is not None and md5.hexdigest().casefold() != obj.md5.casefold():
            raise DriveArchiveError("history download checksum mismatch")
        return b"".join(chunks)

    async def verify_downloaded_artifact(
        self,
        *,
        file_id: str,
        parent_id: str,
        artifact: ArchiveArtifact,
        max_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        """Read actual stored bytes back, not merely Drive object metadata."""
        if parent_id not in {
            self.folders.history, self.folders.manifests,
            self.folders.models, self.folders.reports,
        }:
            raise DriveArchiveError("restore verification outside archive folders")
        if (
            not file_id or any(char not in
                               "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                               for char in file_id)
            or artifact.size_bytes <= 0
            or artifact.size_bytes > max_bytes
        ):
            raise DriveArchiveError("invalid or oversized restore verification target")
        await self._verify_folder_boundary()
        headers = await self._headers()
        response = await self._client.get(
            f"{self.DRIVE_URL}/files/{file_id}",
            params={"fields": "id,name,size,md5Checksum,parents,trashed"},
            headers=headers, follow_redirects=False,
        )
        if response.status_code != 200:
            raise DriveArchiveError("restore metadata inaccessible")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("trashed"):
            raise DriveArchiveError("restore object deleted or invalid")
        obj = self._object(payload)
        if obj.file_id != file_id or parent_id not in obj.parents:
            raise DriveArchiveError("restore object outside configured warehouse")
        self._verify_artifact(obj, artifact)
        sha = hashlib.sha256()
        size = 0
        async with self._client.stream(
            "GET", f"{self.DRIVE_URL}/files/{file_id}",
            params={"alt": "media"}, headers=headers,
            follow_redirects=False,
        ) as downloaded:
            if downloaded.status_code != 200:
                raise DriveArchiveError("warehouse restore read failed")
            async for chunk in downloaded.aiter_bytes():
                size += len(chunk)
                if size > max_bytes or size > artifact.size_bytes:
                    raise DriveArchiveError("warehouse restore exceeds expected size")
                sha.update(chunk)
        if size != artifact.size_bytes or sha.hexdigest() != artifact.sha256:
            raise DriveArchiveError("restored bytes failed SHA256 verification")


    async def read_verified_research_candidates(
        self, *, limit: int = 20, page_token: str | None = None,
        return_next_page: bool = False, known_ids: frozenset[str] = frozenset(),
        name_prefix: str | None = None,
    ) -> list[tuple[str, bytes]] | tuple[list[tuple[str, bytes]], str | None]:
        """Bounded immutable Google Drive candidate import, NEVER live promotion.

        Read-only (no trash, uploads or arbitrary IDs). File ID, model folder,
        media size, checksum and the uploader's appProperties must all match.
        Discovery is only under the configured models folder.
        """
        if self.folders.models is None:
            raise DriveArchiveError("research models folder not configured")
        if not 1 <= limit <= 20:
            raise ValueError("candidate import limit must be 1..20")
        if page_token is not None and (
            not 1 <= len(page_token) <= 1000
            or any(not ch.isascii() or not ch.isprintable() for ch in page_token)
        ):
            raise ValueError("invalid Drive listing cursor")
        await self._verify_folder_boundary()
        folder = self.folders.models
        query = (
            f"'{self._escape_query(folder)}' in parents and trashed = false "
            "and appProperties has { key='rival_kind' and value='model' }"
        )
        if name_prefix:
            query += f" and name contains '{self._escape_query(name_prefix)}'"
        response = await self._client.get(
            f"{self.DRIVE_URL}/files",
            params={
                "q": query, "spaces": "drive", "pageSize": limit,
                **({"pageToken": page_token} if page_token else {}),
                "orderBy": "createdTime desc",
                "fields": "nextPageToken,files(id,name,size,md5Checksum,parents,"
                          "appProperties,trashed)",
            },
            headers=await self._headers(),
        )
        if response.status_code != 200:
            raise DriveArchiveError("research candidate listing unavailable")
        data = response.json()
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list) or len(files) > limit:
            raise DriveArchiveError("invalid or unbounded candidate listing")
        next_page = data.get("nextPageToken")
        if next_page is not None and (
            not isinstance(next_page, str) or not 1 <= len(next_page) <= 1000
            or any(not ch.isascii() or not ch.isprintable() for ch in next_page)
        ):
            raise DriveArchiveError("invalid research pagination cursor")
        candidates = []
        for raw in files:
            if not isinstance(raw, dict) or raw.get("trashed"):
                raise DriveArchiveError("invalid research candidate metadata")
            item = self._object(raw)
            props = raw.get("appProperties") or {}
            expected = props.get("rival_sha256") if isinstance(props, dict) else None
            if (
                folder not in item.parents
                or not isinstance(expected, str) or len(expected) != 64
                or any(ch not in "0123456789abcdef" for ch in expected)
                or not isinstance(item.size_bytes, int)
                or not 0 < item.size_bytes <= MAX_RESEARCH_DOCUMENT_BYTES
                or props.get("rival_kind") != "model"
                or any(ch not in
                       "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                       for ch in item.file_id)
            ):
                raise DriveArchiveError("unverified research candidate source")
            if item.file_id in known_ids:
                # Already imported from these exact verified bytes (the caller
                # passes only fully imported IDs). Metadata is still checked
                # above; re-downloading up to 2.2 MB per file through TLS on
                # the event loop after every restart is what stalled it.
                continue
            media = await self._client.get(
                f"{self.DRIVE_URL}/files/{item.file_id}",
                params={"alt": "media"}, headers=await self._headers(),
                follow_redirects=False,
            )
            if media.status_code != 200:
                raise DriveArchiveError("research model readback unavailable")
            payload = media.content
            if (
                len(payload) != item.size_bytes
                or hashlib.sha256(payload).hexdigest() != expected
            ):
                raise DriveArchiveError("research candidate byte identity mismatch")
            candidates.append((item.file_id, payload))
        return (candidates, next_page) if return_next_page else candidates

    async def read_verified_research_reports(
        self, *, limit: int = 20, page_token: str | None = None,
        return_next_page: bool = False, known_ids: frozenset[str] = frozenset(),
        name_prefix: str | None = None,
    ) -> list[tuple[str, bytes]] | tuple[list[tuple[str, bytes]], str | None]:
        """Bounded immutable Google Drive research-report import.

        Mirror of ``read_verified_research_candidates`` for the reports
        folder: trial reports (``rival-native-source-research-v1``) and
        rejected candidate artifacts (kind="report") live here, while
        eligible candidates live in the models folder. Same verification
        discipline — folder boundary, appProperties rival_sha256 /
        rival_kind, size cap, byte identity — and the same read-only
        contract (no trash, uploads or arbitrary IDs). The research-loop
        driver reads trial outcomes through this path, joined on
        proposal SHA; a report naming no open experiment is ignored.
        """
        if self.folders.reports is None:
            raise DriveArchiveError("research reports folder not configured")
        if not 1 <= limit <= 20:
            raise ValueError("research report import limit must be 1..20")
        if page_token is not None and (
            not 1 <= len(page_token) <= 1000
            or any(not ch.isascii() or not ch.isprintable() for ch in page_token)
        ):
            raise ValueError("invalid Drive listing cursor")
        await self._verify_folder_boundary()
        folder = self.folders.reports
        query = (
            f"'{self._escape_query(folder)}' in parents and trashed = false "
            "and appProperties has { key='rival_kind' and value='report' }"
        )
        if name_prefix:
            query += f" and name contains '{self._escape_query(name_prefix)}'"
        response = await self._client.get(
            f"{self.DRIVE_URL}/files",
            params={
                "q": query, "spaces": "drive", "pageSize": limit,
                **({"pageToken": page_token} if page_token else {}),
                "orderBy": "createdTime desc",
                "fields": "nextPageToken,files(id,name,size,md5Checksum,parents,"
                          "appProperties,trashed)",
            },
            headers=await self._headers(),
        )
        if response.status_code != 200:
            raise DriveArchiveError("research report listing unavailable")
        data = response.json()
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list) or len(files) > limit:
            raise DriveArchiveError("invalid or unbounded research report listing")
        next_page = data.get("nextPageToken")
        if next_page is not None and (
            not isinstance(next_page, str) or not 1 <= len(next_page) <= 1000
            or any(not ch.isascii() or not ch.isprintable() for ch in next_page)
        ):
            raise DriveArchiveError("invalid research pagination cursor")
        reports = []
        for raw in files:
            if not isinstance(raw, dict) or raw.get("trashed"):
                raise DriveArchiveError("invalid research report metadata")
            item = self._object(raw)
            props = raw.get("appProperties") or {}
            expected = props.get("rival_sha256") if isinstance(props, dict) else None
            if (
                folder not in item.parents
                or not isinstance(expected, str) or len(expected) != 64
                or any(ch not in "0123456789abcdef" for ch in expected)
                or not isinstance(item.size_bytes, int)
                or not 0 < item.size_bytes <= MAX_RESEARCH_DOCUMENT_BYTES
                or props.get("rival_kind") != "report"
                or any(ch not in
                       "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                       for ch in item.file_id)
            ):
                raise DriveArchiveError("unverified research report source")
            if item.file_id in known_ids:
                continue
            media = await self._client.get(
                f"{self.DRIVE_URL}/files/{item.file_id}",
                params={"alt": "media"}, headers=await self._headers(),
                follow_redirects=False,
            )
            if media.status_code != 200:
                raise DriveArchiveError("research report readback unavailable")
            payload = media.content
            if (
                len(payload) != item.size_bytes
                or hashlib.sha256(payload).hexdigest() != expected
            ):
                raise DriveArchiveError("research report byte identity mismatch")
            reports.append((item.file_id, payload))
        return (reports, next_page) if return_next_page else reports

    async def ensure_research_output(
        self,
        *,
        artifact: ArchiveArtifact,
        batch_id: str,
        kind: str,
    ) -> DriveObject:
        """Stage/promote immutable candidate model or evaluation report JSON."""
        if kind not in {"model", "report"}:
            raise DriveArchiveError("unsupported research output type")
        parent_id = self.folders.models if kind == "model" else self.folders.reports
        if not parent_id:
            raise DriveArchiveError("research output folder not configured")
        await self._verify_folder_boundary()
        existing = await self._find_batch_object(
            parent_id=parent_id, batch_id=batch_id, kind=kind,
            expected_artifact=artifact,
        )
        if existing is not None:
            self._verify_artifact(existing, artifact)
            await self.verify_downloaded_artifact(
                file_id=existing.file_id, parent_id=parent_id, artifact=artifact,
            )
            return existing
        staged = await self._upload_resumable(
            artifact=artifact, parent_id=self.folders.staging,
            batch_id=batch_id, kind=kind, mime_type="application/json",
        )
        if self.folders.staging not in staged.parents:
            raise DriveArchiveError("research output outside RivaL staging")
        response = await self._client.patch(
            f"{self.DRIVE_URL}/files/{staged.file_id}",
            params={
                "addParents": parent_id,
                "removeParents": self.folders.staging,
                "fields": "id,name,size,md5Checksum,parents",
            },
            headers=await self._headers(),
        )
        if response.status_code != 200:
            raise DriveArchiveError("research output promotion failed")
        promoted = self._object(response.json())
        if parent_id not in promoted.parents or self.folders.staging in promoted.parents:
            raise DriveArchiveError("research output promotion outside boundary")
        self._verify_artifact(promoted, artifact)
        await self.verify_downloaded_artifact(
            file_id=promoted.file_id, parent_id=parent_id, artifact=artifact,
        )
        return promoted

    async def ensure_manifest_file(
        self,
        *,
        artifact: ArchiveArtifact,
        batch_id: str,
    ) -> DriveObject:
        await self._verify_folder_boundary()
        return await self._upload_resumable(
            artifact=artifact,
            parent_id=self.folders.manifests,
            batch_id=batch_id,
            kind="manifest",
            mime_type="application/json",
        )
