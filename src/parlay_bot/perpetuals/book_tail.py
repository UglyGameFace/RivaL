"""Tail book recording for Polymarket 15-minute windows, through close.

The convergence collector's snapshots stop at a median of +805s into
the 900s window (measured 2026-12-11): it enumerates contracts through
the shared reader's ``active()``, whose non-display admission gate
(``MIN_SECONDS_LEFT = 90``) drops a contract 90 seconds before close
to keep alert paths off nearly-expired markets. The execution
simulator's latency wallets (first snapshot at/after decision+5s and
decision+30s, decision at +840s) and its sell-early exit (last
snapshot after the fill, at/before close-60s) therefore have zero
post-decision evidence in 111 of 111 recorded core-call windows.

This module is the narrow recording that closes the gap: for the same
15-minute Polymarket contracts, snapshots from +600s (the simulator
attaches evidence from decision-240s) through window close. It writes
a SEPARATE table on purpose. The frozen fair-value / late-window
graders read ``rival_convergence_book_snapshots`` and select the
snapshot closest to +840s within +/-45s; tail rows in that table
would move future windows' decision snapshots and change a frozen
test's inputs mid-accrual. No grader reads this table -- the
execution simulator (analysis only) unions it in at its own CLI.

Validation is the convergence collector's own fail-closed rule,
reused, not re-implemented: ``clob_snapshot`` drops stale, future,
malformed or empty books whole, and a snapshot whose source time is
after the window's close is rejected at record time (the closed
contract's frozen book is not tail evidence). Collection only: no
model reads these rows to forecast, no order is placed.
"""
from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.convergence_quotes import clob_snapshot

VENUE = "polymarket"
# The simulator attaches snapshots from decision (840s) - 240s; the
# tail starts there so a tail-era window's evidence is complete on
# its own, and runs to the window's close.
TAIL_START_OFFSET_SECONDS = 600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_late_window_book_tail (
    venue TEXT NOT NULL, asset TEXT NOT NULL, contract_id TEXT NOT NULL,
    window_open TEXT NOT NULL, window_close TEXT NOT NULL,
    source_at TEXT NOT NULL, received_at TEXT NOT NULL,
    best_bid DOUBLE PRECISION, best_ask DOUBLE PRECISION,
    bid_size DOUBLE PRECISION, ask_size DOUBLE PRECISION,
    avg_bid DOUBLE PRECISION, avg_ask DOUBLE PRECISION,
    fee_rate DOUBLE PRECISION,
    book_sha256 TEXT NOT NULL,
    PRIMARY KEY (venue, contract_id, source_at)
);
CREATE INDEX IF NOT EXISTS idx_book_tail_window
    ON rival_late_window_book_tail (asset, window_open, source_at);
"""


def _iso(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("snapshot clock requires timezone")
    return value.astimezone(UTC).isoformat()


class BookTailQuotes:
    """Throttled, idempotent storage for tail book snapshots."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False
        self._attempts: dict[str, datetime] = {}

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.store.connect() as conn:
                conn.executescript(_SCHEMA)
            self._ready = True

    def due(self, contract_id: str, now: datetime, *,
            cooldown_seconds: int = 30) -> bool:
        """Per-contract throttle, mirroring the convergence pattern."""
        clock = now.astimezone(UTC)
        self._attempts = {k: v for k, v in self._attempts.items()
                          if clock - v < timedelta(minutes=20)}
        if contract_id in self._attempts and clock - self._attempts[
                contract_id] < timedelta(seconds=cooldown_seconds):
            return False
        self._attempts[contract_id] = clock
        return True

    def record(self, row: dict) -> bool:
        # A book sourced after the window closed is the frozen book of
        # a settled contract, not tail evidence; reject it whole.
        if row["source_at"] > row["window_close"]:
            return False
        self.initialize()
        with self._lock, self.store.connect() as conn:
            cursor = conn.execute(
                """INSERT INTO rival_late_window_book_tail
                   (venue, asset, contract_id, window_open, window_close,
                    source_at, received_at, best_bid, best_ask, bid_size,
                    ask_size, avg_bid, avg_ask, fee_rate, book_sha256)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT DO NOTHING""",
                (row["venue"], row["asset"], row["contract_id"],
                 _iso(row["window_open"]), _iso(row["window_close"]),
                 _iso(row["source_at"]), _iso(row["received_at"]),
                 row.get("best_bid"), row.get("best_ask"),
                 row.get("bid_size"), row.get("ask_size"),
                 row.get("avg_bid"), row.get("avg_ask"),
                 row.get("fee_rate"), row["book_sha256"]),
            )
            return cursor.rowcount > 0

    def record_polymarket(self, *, asset: str, slug: str,
                          window_open: datetime, window_close: datetime,
                          fee_rate: float | None, book,
                          received_at: datetime) -> bool:
        snap = clob_snapshot(book, received_at=received_at)
        if snap is None:
            return False
        return self.record({
            "venue": VENUE, "asset": asset, "contract_id": slug,
            "window_open": window_open, "window_close": window_close,
            "received_at": received_at, "fee_rate": fee_rate,
            **snap,
        })

    def snapshots(self, *, contract_id: str) -> list[dict]:
        """Stored tail snapshots for one contract, in source order."""
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM rival_late_window_book_tail
                   WHERE venue=? AND contract_id=? ORDER BY source_at""",
                (VENUE, contract_id),
            ).fetchall()
        return [dict(row) for row in rows]


def tail_rows(store) -> list[dict]:
    """Every recorded tail row, in (asset, window_open, source_at) order.

    Bounded by the registered footprint (~3,840 rows/day from the
    2026-12-11 deploy); the simulator CLI is this reader's only caller
    and runs it against the same store the graders' loader reads.
    """
    quotes = BookTailQuotes(store)
    quotes.initialize()
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT * FROM rival_late_window_book_tail
               ORDER BY asset, window_open, source_at"""
        ).fetchall()
    return [dict(row) for row in rows]


def attach_tail_windows(store, windows: list[dict]) -> dict:
    """Union tail snapshots into simulator windows (analysis only).

    ``windows`` are ``fair_value_evaluation.load_windows`` dicts. Tail
    snapshots are appended to the window whose contract they belong
    to; a contract that exists only in the tail table becomes a new
    window dict in the loader's own shape, with the loader's strike
    preference chain (collector-resolved reference levels, then
    oracle/AI-call evidence), the venue's recorded settlement, and
    the settlement-index tick slice for its span. Anything missing
    stays None and is excluded downstream by the call builder --
    never approximated. No grading code path calls this.
    """
    import bisect

    from parlay_bot.perpetuals import fair_value_evaluation as _fv

    rows = tail_rows(store)
    by_contract: dict[str, list[dict]] = {}
    for row in rows:
        by_contract.setdefault(str(row["contract_id"]), []).append(row)

    known = {str(w["contract_id"]): w for w in windows}
    merged = 0
    for contract_id, snaps in by_contract.items():
        window = known.get(contract_id)
        if window is None:
            continue
        present = {str(s.get("source_at")) for s in window["snapshots"]}
        for snap in snaps:
            if str(snap["source_at"]) in present:
                continue
            window["snapshots"].append(snap)
            present.add(str(snap["source_at"]))
        window["snapshots"].sort(key=lambda s: str(s["source_at"]))
        merged += 1

    seeded = 0
    pending = {cid: snaps for cid, snaps in by_contract.items()
               if cid not in known}
    if pending:
        seeded = _seed_tail_windows(store, pending, windows, _fv, bisect)
    return {"tail_rows": len(rows), "merged_windows": merged,
            "seeded_windows": seeded}


def _seed_tail_windows(store, pending: dict, windows: list[dict],
                       fv, bisect) -> int:
    """Build loader-shaped window dicts for tail-only contracts."""
    slugs = sorted(pending)
    refs: dict[str, float] = {}
    results: dict[str, int] = {}
    with store.connect() as conn:
        if fv._table_exists(store, conn,
                            "rival_convergence_reference_levels"):
            marks = ",".join("?" for _ in slugs)
            for row in conn.execute(
                    "SELECT contract_id, reference_level"
                    " FROM rival_convergence_reference_levels"
                    f" WHERE venue='polymarket' AND contract_id IN ({marks})",
                    slugs).fetchall():
                value = fv._snapshot_reference(row["reference_level"])
                if value is not None:
                    refs[str(row["contract_id"])] = value
        for table in ("rival_poly_oracle_observations",
                      "rival_polymarket_ai_calls"):
            if not fv._table_exists(store, conn, table):
                continue
            marks = ",".join("?" for _ in slugs)
            for row in conn.execute(
                    f"SELECT slug, evidence_json FROM {table}"
                    f" WHERE slug IN ({marks})", slugs).fetchall():
                slug = str(row["slug"])
                if slug not in refs:
                    value = fv._reference_from_evidence(row["evidence_json"])
                    if value is not None:
                        refs[slug] = value
        if fv._table_exists(store, conn, "rival_polymarket_ai_outcomes"):
            marks = ",".join("?" for _ in slugs)
            for row in conn.execute(
                    "SELECT slug, direction FROM rival_polymarket_ai_outcomes"
                    f" WHERE slug IN ({marks})", slugs).fetchall():
                direction = str(row["direction"]).upper()
                if direction == "UP":
                    results[str(row["slug"])] = 1
                elif direction == "DOWN":
                    results[str(row["slug"])] = 0
        # Tick slices per asset over the seeded windows' spans only --
        # never the loader's full-series read.
        spans: dict[str, tuple[datetime, datetime]] = {}
        for slug, snaps in pending.items():
            opened = fv._parse_time(snaps[0]["window_open"])
            close = fv._parse_time(snaps[0]["window_close"])
            if opened is None or close is None:
                continue
            asset = str(snaps[0]["asset"])
            lo = opened - timedelta(seconds=fv.VOL_LOOKBACK_SECONDS)
            span = spans.get(asset)
            spans[asset] = (min(span[0], lo) if span else lo,
                            max(span[1], close) if span else close)
        series: dict[str, list] = {}
        if fv._table_exists(store, conn, "rival_settlement_index_ticks"):
            for asset, (lo, hi) in spans.items():
                ticks = []
                for row in conn.execute(
                        "SELECT source_at, value"
                        " FROM rival_settlement_index_ticks"
                        " WHERE venue='polymarket' AND asset=?"
                        " AND source_at>=? AND source_at<=?"
                        " ORDER BY source_at",
                        (asset, lo.isoformat(), hi.isoformat())).fetchall():
                    stamp = fv._parse_time(row["source_at"])
                    if stamp is not None:
                        ticks.append((stamp, float(row["value"])))
                series[asset] = ticks

    seeded = 0
    for slug, snaps in pending.items():
        opened = fv._parse_time(snaps[0]["window_open"])
        close = fv._parse_time(snaps[0]["window_close"])
        if opened is None or close is None:
            continue
        asset = str(snaps[0]["asset"])
        ticks = series.get(asset) or []
        stamps = [stamp for stamp, _ in ticks]
        lo = bisect.bisect_left(
            stamps, opened - timedelta(seconds=fv.VOL_LOOKBACK_SECONDS))
        hi = bisect.bisect_right(stamps, close)
        windows.append({
            "venue": VENUE, "asset": asset, "contract_id": slug,
            "window_open": opened, "window_close": close,
            "strike": refs.get(slug), "settlement": results.get(slug),
            "snapshots": list(snaps), "index_ticks": ticks[lo:hi],
            "recording_days": 0, "recording_first_full_start": None,
            "recording_last_tick": None,
        })
        seeded += 1
    windows.sort(key=lambda w: (str(w["venue"]), str(w["asset"]),
                                w["window_open"]))
    return seeded
