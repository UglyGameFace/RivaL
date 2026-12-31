"""The Desk-face door for owner target-line calls.

The owner order (2026-12-30) was one call path with two doors: the
Discord ``/line`` command shipped first, and this bridge is the
second door — the Trading Desk face at desk.the420lobby.com. The
Desk is a Cloudflare Worker; nothing can connect inbound to the
bot (Discloud private network), so the bot polls the worker
outbound, the same direction as every other bot-to-web path here:

- the page posts a line request to the worker, which queues it;
- this bridge polls the signed ``/line-pending`` endpoint, runs
  each request through the SAME ``TargetLineCalls.request_call``
  the ``/line`` command uses (``source='desk'``, the worker's
  request id as the engine's request key, so a repeat delivery can
  never log twice), and posts the finished card back to
  ``/line-result``;
- the family's own record — the owner's line calls and their
  grades — is posted to ``/line-record`` whenever it changes, and
  the Desk renders it from there. The grades themselves are still
  written by the engine's own grading sweep; this bridge only
  carries requests in and records out.

Selection and watches (owner order 2026-12-31): the Desk form's
timeframe and market pick lists are fed by the engine's market
board, which this bridge posts to ``/line-markets`` on a slow
cadence — the board is a read the bot computes, the worker only
holds it for the page. A Desk submission can also carry
``kind: "watch"`` (start a standing watch through the same
engine; the watch itself is evaluated bot-side by the engine's
watch sweep, never here) or ``kind: "cancel_watch"`` with the
watch's key (a state change on the record, answered with the
watch's card). The instant ``/line`` behavior is unchanged.

The line endpoints have their OWN secret (``DESK_LINE_SECRET`` on
the worker, ``RIVAL_DESK_LINE_SECRET`` here), separate from the
Desk snapshot ingest secret: holding the line secret lets the bot
answer line requests, nothing more. Signing mirrors the Desk's
established pattern — HMAC-SHA256 over the exact transmitted
bytes, ``X-Desk-Signature`` header, a ``sent_at`` stamp inside the
body the worker freshness-checks. Calls only: nothing here places
a bet or an order; the bridge moves requests and cards, and the
engine it drives never places anything either.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime

import httpx

from parlay_bot.perpetuals.target_line_calls import parse_settle

_LOG = logging.getLogger(__name__)

# Cloudflare's edge answers 403 (error 1010) to default HTTP-client
# user agents — measured live 2026-12-01 on the live-stream ingest.
# Every bridge request carries a browser UA, the same identity the
# stream relay uses.
DESK_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

POLL_SECONDS = 4.0
# The record is re-posted the moment it changes; this slower floor
# also re-posts an unchanged record a few times an hour so a worker
# that lost its copy (a fresh KV) heals without a new call.
RECORD_REFRESH_SECONDS = 900.0
# The market board behind the Desk form's pick lists is rebuilt
# and re-posted on this cadence: fresh enough that a picked
# market's line and prices are the venue's current ones, slow
# enough that the venue reads stay a background hum.
MARKETS_REFRESH_SECONDS = 60.0


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def sign(secret: str, body: bytes) -> str:
    """The Desk's signature: hex HMAC-SHA256 over the exact bytes."""
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class TargetLineDeskBridge:
    """Polls the Desk worker for line requests; answers via the engine.

    ``engine`` is the bot's shared ``TargetLineCalls`` — the exact
    object the ``/line`` command consults, never a second engine.
    """

    def __init__(self, engine, *, base_url: str, secret: str,
                 client: httpx.AsyncClient | None = None,
                 poll_seconds: float = POLL_SECONDS) -> None:
        self.engine = engine
        self.base_url = base_url.rstrip("/")
        self._secret = secret
        self._client = client
        self.poll_seconds = poll_seconds
        self._record_hash: str | None = None
        self._record_posted_at: datetime | None = None
        self._markets_posted_at: datetime | None = None

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0),
                headers={"user-agent": DESK_USER_AGENT})
        return self._client

    async def _post(self, path: str, payload: dict) -> dict | None:
        body = json.dumps(payload, sort_keys=True).encode()
        try:
            response = await self._http().post(
                f"{self.base_url}{path}", content=body,
                headers={
                    "content-type": "application/json",
                    "x-desk-signature": sign(self._secret, body),
                })
            response.raise_for_status()
            parsed = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            _LOG.info("owner-line Desk post failed path=%s error=%s",
                      path, type(exc).__name__)
            return None
        return parsed if isinstance(parsed, dict) else None

    # -- requests in, cards out -----------------------------------------

    async def poll_once(self, *, now: datetime | None = None) -> int:
        """Answer every queued Desk request once. Returns the count.

        A request whose inputs cannot be a consult at all (a settle
        time that does not parse, a line that is not a number) is
        answered with the plain error as its card and never reaches
        the engine — the same treatment the /line command gives it,
        and nothing is logged, because no consult happened.
        """
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        reply = await self._post(
            "/line-pending", {"sent_at": _iso(stamp)})
        if reply is None:
            return 0
        requests = reply.get("requests")
        if not isinstance(requests, list):
            return 0
        answered = 0
        for request in requests:
            if not isinstance(request, dict) or not request.get("id"):
                continue
            await self._answer(request, now=stamp)
            answered += 1
        return answered

    async def _answer(self, request: dict, *, now: datetime) -> None:
        request_id = str(request["id"])
        kind = str(request.get("kind") or "call")
        if kind == "cancel_watch":
            await self._answer_cancel(request_id, request, now=now)
            return
        payload: dict = {"sent_at": _iso(now), "id": request_id}
        try:
            line = float(request.get("line"))
        except (TypeError, ValueError):
            payload.update(
                status="error",
                card=["The line has to be a positive price."])
            await self._post("/line-result", payload)
            return
        try:
            settle_at = parse_settle(
                str(request.get("settle") or ""), now=now)
        except ValueError as exc:
            payload.update(status="error", card=[str(exc)])
            await self._post("/line-result", payload)
            return
        if kind == "watch":
            try:
                watch = await self.engine.create_watch(
                    asset=str(request.get("asset") or ""),
                    line=line, settle_at=settle_at,
                    market_text=request.get("market") or None,
                    now=now, source="desk", request_key=request_id)
            except ValueError as exc:
                payload.update(status="error", card=[str(exc)])
                await self._post("/line-result", payload)
                return
            payload.update(
                status="done", decision="watching",
                watch_key=watch["watch_key"], card=watch["card"])
            await self._post("/line-result", payload)
            return
        try:
            result = await self.engine.request_call(
                asset=str(request.get("asset") or ""),
                line=line, settle_at=settle_at,
                market_text=request.get("market") or None,
                now=now, source="desk", request_key=request_id)
        except ValueError as exc:
            payload.update(status="error", card=[str(exc)])
            await self._post("/line-result", payload)
            return
        payload.update(
            status="done", decision=result["decision"],
            call_key=result["call_key"], card=result["card"])
        await self._post("/line-result", payload)

    async def _answer_cancel(self, request_id: str, request: dict,
                             *, now: datetime) -> None:
        """A watch cancellation: a state change on the record,
        answered with the watch's own card (or the plain reason it
        cannot be cancelled). Nothing is ever deleted."""
        payload: dict = {"sent_at": _iso(now), "id": request_id}
        watch_id = str(request.get("watch_id") or "")
        if not watch_id:
            payload.update(
                status="error",
                card=["That cancel did not name a watch."])
            await self._post("/line-result", payload)
            return
        try:
            watch = await self.engine.cancel_watch(watch_id, now=now)
        except ValueError as exc:
            payload.update(status="error", card=[str(exc)])
            await self._post("/line-result", payload)
            return
        payload.update(
            status="done", decision=watch["state"],
            watch_key=watch["watch_key"], card=watch["card"])
        await self._post("/line-result", payload)

    # -- the family's record out -----------------------------------------

    async def record_payload(self, *, now: datetime) -> dict:
        calls = await asyncio.to_thread(
            self.engine.recent_calls, limit=20)
        watches = await asyncio.to_thread(
            self.engine.recent_watches, limit=20)
        summary = await asyncio.to_thread(self.engine.summary)
        return {
            "schema": 2,
            "generated_at": _iso(now),
            "summary": summary,
            "calls": calls,
            "watches": watches,
        }

    async def publish_markets(self, *, now: datetime | None = None,
                              force: bool = False) -> bool:
        """Post the engine's market board to the Desk worker.

        The board feeds the form's timeframe/market pick lists;
        the worker only holds it. Returns True when a post was
        made (the refresh cadence, or ``force``). A failed board
        build or post simply retries next cycle — the form keeps
        its own-line path either way.
        """
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        due = (
            self._markets_posted_at is None
            or (stamp - self._markets_posted_at).total_seconds()
            >= MARKETS_REFRESH_SECONDS)
        if not force and not due:
            return False
        try:
            board = await asyncio.wait_for(
                self.engine.market_board(now=stamp), timeout=50)
        except Exception:  # noqa: BLE001 - next cycle retries
            _LOG.info("owner-line market board build failed",
                      exc_info=True)
            return False
        reply = await self._post(
            "/line-markets", {"sent_at": _iso(stamp), "board": board})
        if reply is None:
            return False
        self._markets_posted_at = stamp
        return True

    async def sync_record(self, *, now: datetime | None = None,
                          force: bool = False) -> bool:
        """Post the line-call record to the Desk when it changed.

        Returns True when a post was made. The change test hashes
        the record without its generated stamp, so a grading sweep
        landing a grade — not the clock — is what triggers a post;
        ``force`` (or the refresh floor) re-posts regardless.
        """
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        record = await self.record_payload(now=stamp)
        fingerprint = dict(record)
        fingerprint.pop("generated_at", None)
        digest = hashlib.sha256(json.dumps(
            fingerprint, sort_keys=True, default=str).encode()
        ).hexdigest()
        due = (
            self._record_posted_at is None
            or (stamp - self._record_posted_at).total_seconds()
            >= RECORD_REFRESH_SECONDS)
        if not force and not due and digest == self._record_hash:
            return False
        reply = await self._post(
            "/line-record", {"sent_at": _iso(stamp), "record": record})
        if reply is None:
            return False
        self._record_hash = digest
        self._record_posted_at = stamp
        return True

    # -- the loop ----------------------------------------------------------

    async def run(self) -> None:
        """Poll and sync until cancelled (the bot's worker wrapper
        owns the lifecycle). A failed cycle logs and retries on the
        next poll — the Desk queue holds the requests meanwhile."""
        while True:
            try:
                answered = await self.poll_once()
                await self.sync_record(force=answered > 0)
                await self.publish_markets()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - next poll retries
                _LOG.warning("owner-line Desk bridge cycle failed",
                             exc_info=True)
            await asyncio.sleep(self.poll_seconds)
