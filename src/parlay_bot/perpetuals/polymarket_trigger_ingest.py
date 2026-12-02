"""Engine rebuild S4 — signed issuance ingest for the Virginia watcher.

The trigger hot path also runs in a small watcher app close to
Polymarket's US infrastructure. The watcher holds NO database
credential: it signs each issuance record (the exact kwargs of the
challenger's ``record_call`` / ``record_rejection``) with a shared
HMAC secret and sends the signed records to an endpoint on the bot
host; the bot host verifies and writes them into the challenger
tables.

Exactly-once is a receiver-side property, matching the standard the
Trading Desk's sync proved live (dedupe on a content hash at the
receiver; replays are no-ops):

* every record carries ``record_id`` = sha256 of its canonical
  payload; the receiver logs ids in ``rival_poly_trigger_ingest_seen``
  (primary key, insert-or-ignore) and applies a record only the
  first time its id is seen — retries and crash replays dedupe;
* underneath that, the call table itself is keyed (model, slug)
  with ON CONFLICT DO NOTHING, so even a re-signed duplicate of the
  same window's call cannot double-land, and the in-bot loop and
  the watcher racing the same window produce exactly one call row.

The sender marks records delivered only after the receiver ACKs
them. The receiver core (``apply_signed_records``) is
transport-agnostic: the HTTP endpoint below calls it, and so does
the stdin receiver used while the bot host has no public inbound
route. The endpoint ships with the bot, so the move to a public
host changes only the sender's target — no redesign.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime

_LOG = logging.getLogger("parlay_bot.polymarket_trigger_ingest")

SEEN_DDL = """
CREATE TABLE IF NOT EXISTS rival_poly_trigger_ingest_seen (
    record_id TEXT PRIMARY KEY,
    slug TEXT,
    model TEXT,
    applied_at TEXT NOT NULL
);
"""


def canonical_payload(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True,
                      separators=(",", ":")).encode()


def record_id_for(payload: dict) -> str:
    return hashlib.sha256(canonical_payload(payload)).hexdigest()


def sign_record(secret: str, payload: dict) -> str:
    return hmac.new(secret.encode(), canonical_payload(payload),
                    hashlib.sha256).hexdigest()


def signed_line(secret: str, payload: dict) -> str:
    """One outbox line: the payload (with its record_id) plus the
    HMAC signature over the canonical payload."""
    payload = {**payload, "record_id": record_id_for(payload)}
    return json.dumps({"payload": payload,
                       "sig": sign_record(secret, payload)},
                      sort_keys=True)


def initialize_seen(store) -> None:
    with store.connect() as conn:
        conn.executescript(SEEN_DDL)


def _is_seen(store, record_id: str) -> bool:
    with store.connect() as conn:
        return conn.execute(
            "SELECT 1 FROM rival_poly_trigger_ingest_seen "
            "WHERE record_id=?", (record_id,)).fetchone() is not None


def _mark_seen(store, payload: dict) -> None:
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO rival_poly_trigger_ingest_seen "
            "(record_id, slug, model, applied_at) VALUES (?,?,?,?) "
            "ON CONFLICT(record_id) DO NOTHING",
            (payload["record_id"], payload.get("slug"),
             payload.get("model"),
             datetime.now().astimezone().isoformat()))


def _apply_one(challenger, payload: dict) -> str:
    kwargs = dict(payload["kwargs"])
    kind = payload.get("kind")
    if kind == "call":
        kwargs["issued_at"] = datetime.fromisoformat(kwargs["issued_at"])
        inserted = challenger.record_call(**kwargs)
    elif kind == "rejection":
        kwargs["recorded_at"] = datetime.fromisoformat(
            kwargs["recorded_at"])
        inserted = challenger.record_rejection(**kwargs)
    else:
        return "bad_kind"
    return "inserted" if inserted else "duplicate"


def apply_signed_records(lines, challenger, *, secret: str) -> list[dict]:
    """Verify and apply signed record lines against the challenger.
    One status dict per line: inserted / duplicate / bad_signature /
    bad_record / error. A bad line never blocks the rest."""
    initialize_seen(challenger.store)
    results: list[dict] = []
    for line in lines:
        if not line or not line.strip():
            continue
        try:
            envelope = json.loads(line)
            payload = envelope["payload"]
            sig = str(envelope["sig"])
            if payload["record_id"] != record_id_for(
                    {k: v for k, v in payload.items()
                     if k != "record_id"}):
                raise ValueError("record_id mismatch")
        except Exception:  # noqa: BLE001 - malformed: named, skipped
            results.append({"status": "bad_record"})
            continue
        if not hmac.compare_digest(sig, sign_record(secret, payload)):
            results.append({"status": "bad_signature",
                            "slug": payload.get("slug")})
            continue
        if _is_seen(challenger.store, payload["record_id"]):
            results.append({"status": "duplicate",
                            "slug": payload.get("slug"),
                            "model": payload.get("model")})
            continue
        try:
            status = _apply_one(challenger, payload)
        except Exception as exc:  # noqa: BLE001 - per-record isolation
            # Not marked seen: a later retry can still land it.
            _LOG.warning("trigger ingest apply failed for %s: %s",
                         payload.get("slug"), exc)
            results.append({"status": "error",
                            "slug": payload.get("slug"),
                            "error": str(exc)})
            continue
        _mark_seen(challenger.store, payload)
        results.append({"status": status, "slug": payload.get("slug"),
                        "model": payload.get("model")})
    return results


def summarize(results: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return counts


def make_http_app(challenger, *, secret: str, after_apply=None):
    """The bot-host endpoint: POST /trigger-ingest with a JSON body
    {"lines": [...]} returns {"results": [...], "counts": {...}}.
    Every line is individually signature-verified; no other route.
    ``after_apply`` (slice S5b) is an optional receiver-side hook run
    with the per-record results after a batch lands — the bot uses
    it to record as-of learner reads for the fires just ingested.
    A failing hook never fails the ingest."""
    from aiohttp import web

    async def ingest(request):
        try:
            body = await request.json()
            lines = body["lines"]
            if not isinstance(lines, list) \
                    or not all(isinstance(x, str) for x in lines):
                raise ValueError("lines must be a list of strings")
        except Exception:  # noqa: BLE001 - one shape for bad input
            return web.json_response({"error": "bad_request"}, status=400)
        results = apply_signed_records(lines, challenger, secret=secret)
        if after_apply is not None:
            try:
                after_apply(results)
            except Exception:  # noqa: BLE001 - hook is additive only
                _LOG.exception("trigger ingest after_apply hook failed")
        return web.json_response({"results": results,
                                  "counts": summarize(results)})

    app = web.Application()
    app.router.add_post("/trigger-ingest", ingest)
    return app


async def start_http_endpoint(challenger, *, secret: str, port: int,
                              after_apply=None):
    """Bind the ingest endpoint; returns the runner (kept alive by
    the caller). Only called when a secret is configured."""
    from aiohttp import web

    runner = web.AppRunner(make_http_app(
        challenger, secret=secret, after_apply=after_apply))
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    _LOG.info("trigger ingest endpoint listening on port %d", port)
    return runner
