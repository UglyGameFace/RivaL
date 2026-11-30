"""Prospective, source-specific model contest on one immutable contract snapshot.

Brier vs contemporaneous normalized CLOB midpoints; economics at recorded
10-share ask depth + exact published fee. Prospective betting e-processes
permit continuous evaluation without a calendar blackout. A fixed lifetime
error budget covers all models, twelve markets and settlement schemas.
No legacy rows become new-policy evidence. See POLYMARKET_MODEL_CONTEST.md.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

ALPHA = .05
MIN_CONTRACTS = 300
MIN_TRADES = 150
MIN_COVERAGE = .8
POLICY = "sequential-betting-v4-replayed-book-cost"
BET_FRACTIONS = (.01, .03, .1, .3, .5, .8)
CHECKPOINT_ELAPSED = .20
CHECKPOINT_WIDTH = timedelta(seconds=20)
EDGE = .03
STRESS = .01  # additional adverse cents/share, not a claim of actual fills
BOOK = "polymarket-terminal-book-logistic-v1"
FORMULA = "digital-gbm-ewma-v2"
JUMP = "digital-merton-moments-v1"
PRESSURE = "digital-queue-microprice-v1"
MODELS = (BOOK, FORMULA, JUMP, PRESSURE)
# Contestants added after the four declared ones. They are NOT in MODELS:
# each takes a slot from the half of the error budget reserved for later
# identities (_test_alpha), so the declared models' tests are unchanged.
LAG = "digital-odds-lag-logistic-v1"
LATER_MODELS = (LAG,)
ASSETS = ("BTC", "ETH", "SOL", "XRP")
HORIZONS = (5, 15, 60)


def label(model: str) -> str:
    known = {BOOK: "Book logistic", FORMULA: "GBM + EWMA", JUMP: "Jump diffusion",
             PRESSURE: "Queue pressure", LAG: "Odds-lag learner"}.get(model)
    if known:
        return known
    if model.startswith("pooled:"):
        # Menu untangle Phase 4: the pooled family id carries its
        # horizon (pooled_<h>m_<recipe digest>@<weights sha>) — name
        # the horizon, never a slice of the weights SHA, which read
        # as a name ("Pooled 5ee9") but identified nothing.
        match = re.search(r"pooled_(\d+)m_", model)
        return f"Pooled {match.group(1)}m" if match else "Pooled model"
    return model[:24]


def settlement_schema(notice) -> str | None:
    """Source identity + payoff, kept separate even within one coin/timeframe."""
    source = str(getattr(notice, "resolution_source", "") or "").lower()
    rules = str(getattr(notice, "rules", "") or "").lower()
    host = urlsplit(source).hostname
    twap = "twap" in rules or "time-weighted average" in rules
    if host == "data.chain.link" and notice.asset.lower() + "-usd" in source:
        if twap:
            if "twap-60s" not in source or re.search(r"60[ -]?(?:second|sec|s)", rules) is None:
                return None
            kind = "twap60"
        elif "twap" not in source and "chainlink" in rules:
            kind = "terminal"
        else:
            return None
    elif (host in ("www.binance.com", "binance.com") and not twap and "binance" in rules
          and notice.horizon == 60 and f"/{notice.asset.lower()}_usdt" in source
          and f"{notice.asset.lower()}/usdt" in rules):
        kind = "terminal"
    else:
        return None
    return source + "|" + kind


def checkpoint(notice, now: datetime) -> bool:
    target = notice.issued + timedelta(minutes=notice.horizon * CHECKPOINT_ELAPSED)
    return (target <= now <= target + CHECKPOINT_WIDTH
            and target <= notice.quote_at <= now < notice.expires
            and now - notice.quote_at <= timedelta(seconds=25))


def implied_bet(p: float, up_cost: float | None, down_cost: float | None):
    """One predetermined side/WAIT; no later search for a cheaper entry."""
    choices = [(side, chance-cost, cost) for side, chance, cost in
               (("UP", p, up_cost), ("DOWN", 1-p, down_cost))
               if cost is not None and math.isfinite(cost) and 0 < cost < 1
               and chance-cost >= EDGE]
    return max(choices, key=lambda x: x[1], default=None)



def _replay_ask_fills(fills: object, rate: float) -> tuple[float, float] | None:
    """Reprice the frozen ten-share ask trace using the published per-level fee.

    The independent replay rejects missing depth, scrambled prices, extra
    fills and optimistic source costs. The transport checksum is not a venue
    signature; this checks RivaL's original cost calculation instead.
    """
    if not isinstance(fills, list) or not 1 <= len(fills) <= 256:
        return None
    if not math.isfinite(rate) or not 0 <= rate <= 1:
        return None
    remaining, total, previous = 10.0, 0.0, 0.0
    first = None
    for level in fills:
        if not isinstance(level, list) or len(level) != 2:
            return None
        try:
            if any(isinstance(v, bool) for v in level):
                return None
            price, amount = map(float, level)
        except (ValueError, TypeError, OverflowError):
            return None
        if (not math.isfinite(price) or not math.isfinite(amount)
                or not previous <= price < 1 or price <= 0
                or not 0 < amount <= remaining + 1e-9):
            return None
        if first is None:
            first = price
        # Same 5-decimal fee rounding as _average_cost at issue.
        total += amount * price + round(amount * (rate * price * (1 - price)), 5)
        remaining -= amount
        previous = price
    if abs(remaining) > 1e-8:
        return None
    return first, total / 10.0


def _verified_source_cost(raw: dict, issued_at: datetime) -> dict | None:
    """Verify a frozen, exact-token fee/book receipt before counting economics.

    This is used both when the prediction is FIRST recorded and later for
    individual read-only contract audits. Source SHA-256 proves internal
    integrity, not a signed CLOB response or an actual exchange fill.
    """
    source = raw.get("fee_source_receipt")
    if not isinstance(source, dict):
        return None
    try:
        receipt_hash = source["receipt_sha256"]
        signed = {key: value for key, value in source.items() if key not in (
            "receipt_sha256", "cost_status", "actual_fills_proven")}
        checked_hash = hashlib.sha256(json.dumps(
            signed, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()
        received = datetime.fromisoformat(source["received_at"])
        quoted = datetime.fromisoformat(source["quote_at"])
        utc_issue = issued_at.astimezone(UTC)
        rate = float(source["fee_rate"])
        yes = float(raw["up_ask"])
        no = float(raw["down_ask"])
        yes_cost = float(raw["up_cost"])
        no_cost = float(raw["down_cost"])
        fee_enabled = source["fees_enabled"]
        fee_schedule = source["fee_schedule"]
        token_up, token_down = source["up_token_id"], source["down_token_id"]
        up_replayed = _replay_ask_fills(source.get("up_ask_fills"), rate)
        down_replayed = _replay_ask_fills(source.get("down_ask_fills"), rate)
        fee_terms_ok = (
            fee_enabled is False and rate == 0.0
            or fee_enabled is True and isinstance(fee_schedule, dict)
            and float(fee_schedule["exponent"]) == 1.0
            and float(fee_schedule["rate"]) == rate
            and 0 < rate <= 1
        )
        if not (
            source.get("cost_status") == "gamma_fee_and_depth_paper_only"
            and source.get("actual_fills_proven") is False
            and isinstance(receipt_hash, str) and receipt_hash == checked_hash
            and received.utcoffset() is not None and quoted.utcoffset() is not None
            and utc_issue.utcoffset() is not None
            and 0 <= (utc_issue-received).total_seconds() <= 25
            and 0 <= (received-quoted).total_seconds() <= 25
            and source["quote_at"] == raw["quote_at"]
            and source["slug"] == raw["slug"]
            and source["condition_id"] == raw["condition_id"]
            and token_up != token_down
            and token_up == raw.get("up_token_id")
            and token_down == raw.get("down_token_id")
            and all(isinstance(token, str) and token.isascii()
                    and token.isdecimal() and len(token) > 30
                    for token in (token_up, token_down))
            and all(isinstance(source.get(name), str)
                    and re.fullmatch(r"[0-9a-f]{64}", source[name])
                    for name in ("up_book_sha256", "down_book_sha256"))
            and source["shares"] == 10.0
            and isinstance(fee_enabled, bool) and fee_terms_ok
            and math.isfinite(rate)
            and raw.get("fee_rate") == rate
            and up_replayed is not None and down_replayed is not None
            and raw.get("up_bid") == source.get("up_best_bid")
            and raw.get("down_bid") == source.get("down_best_bid")
            and all(math.isfinite(x) for x in (yes, no, yes_cost, no_cost))
            and 0 < yes <= yes_cost < 2
            and 0 < no <= no_cost < 2
            and up_replayed[0] == yes and down_replayed[0] == no
            and math.isclose(up_replayed[1], yes_cost, rel_tol=0, abs_tol=1e-9)
            and math.isclose(down_replayed[1], no_cost, rel_tol=0, abs_tol=1e-9)
        ):
            return None
        return {
            "source_receipt_sha256": receipt_hash,
            "up_token_id": token_up, "down_token_id": token_down,
            "quoted_at": source["quote_at"], "received_at": source["received_at"],
            "up_cost_per_share": yes_cost, "down_cost_per_share": no_cost,
            "shares": 10.0, "fee_rate": rate,
        }
    except (KeyError, TypeError, ValueError, OverflowError):
        return None



class Contest:
    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False

    def initialize(self, *, now: datetime | None = None):
        with self._lock:
            if self._initialized:
                return
            with self.store.connect() as conn:
                auto_id = self.store.database.auto_increment_primary_key
                conn.executescript(f"""
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_models (
                        model TEXT PRIMARY KEY, enrolled_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_rounds (
                        slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL, schema_key TEXT NOT NULL,
                        opens_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                        issued_at TEXT NOT NULL, quote_at TEXT NOT NULL,
                        market_up DOUBLE PRECISION NOT NULL,
                        up_cost DOUBLE PRECISION, down_cost DOUBLE PRECISION,
                        evidence_sha256 TEXT NOT NULL, evidence_json TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_poly_contest_expiry
                        ON rival_poly_contest_rounds(asset,horizon,expires_at);
                    CREATE INDEX IF NOT EXISTS idx_rival_poly_contest_rounds_expiry_cover
                        ON rival_poly_contest_rounds(expires_at,slug,condition_id);
                    -- Only records frozen at original issue time with exact
                    -- fee/book/token/size provenance can enter money scoring.
                    -- Never manufacture this row for older contest receipts.
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_cost_proof (
                        slug TEXT PRIMARY KEY,
                        evidence_sha256 TEXT NOT NULL,
                        source_receipt_sha256 TEXT NOT NULL,
                        issued_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_forecasts (
                        slug TEXT NOT NULL, model TEXT NOT NULL,
                        probability_up DOUBLE PRECISION NOT NULL,
                        weights_sha256 TEXT NOT NULL, PRIMARY KEY(slug,model)
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_policies (
                        policy TEXT PRIMARY KEY, started_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_model_slots (
                        id {auto_id}, model TEXT NOT NULL UNIQUE
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_markets (
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL,
                        next_scope INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(asset,horizon)
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_scopes (
                        asset TEXT NOT NULL, horizon INTEGER NOT NULL, schema_key TEXT NOT NULL,
                        test_index INTEGER NOT NULL, started_at TEXT NOT NULL,
                        PRIMARY KEY(asset,horizon,schema_key), UNIQUE(asset,horizon,test_index)
                    );
                    CREATE TABLE IF NOT EXISTS rival_poly_contest_display (
                        slug TEXT PRIMARY KEY, model TEXT NOT NULL, qualified INTEGER NOT NULL
                    );
                """)
                stamp = (now or datetime.now(UTC)).isoformat()
                conn.execute("INSERT INTO rival_poly_contest_policies VALUES (?,?) ON CONFLICT DO NOTHING",
                             (POLICY, stamp))
                for model in MODELS:
                    conn.execute("INSERT INTO rival_poly_contest_models VALUES (?,?) ON CONFLICT DO NOTHING",
                                 (model, stamp))
                for asset in ASSETS:
                    for horizon in HORIZONS:
                        conn.execute("INSERT INTO rival_poly_contest_markets(asset,horizon) VALUES (?,?) "
                                     "ON CONFLICT DO NOTHING", (asset, horizon))
                # Existing identities get slots before new-policy outcomes;
                # enrollment order, never performance, determines the budget.
                for row in conn.execute("SELECT model FROM rival_poly_contest_models "
                                        "ORDER BY enrolled_at,model").fetchall():
                    self._model_slot(conn, row["model"])
            self._initialized = True

    @staticmethod
    def _model_slot(conn, model):
        if model not in MODELS and conn.execute(
                "SELECT id FROM rival_poly_contest_model_slots WHERE model=?", (model,)).fetchone() is None:
            conn.execute("INSERT INTO rival_poly_contest_model_slots(model) VALUES (?) "
                         "ON CONFLICT DO NOTHING", (model,))

    @staticmethod
    def _scope_slot(conn, notice, schema, stamp):
        params = notice.asset, notice.horizon, schema
        if conn.execute("SELECT test_index FROM rival_poly_contest_scopes "
                        "WHERE asset=? AND horizon=? AND schema_key=?", params).fetchone() is None:
            # Atomic on both databases. Racing inserts can waste an index,
            # which only makes later thresholds more conservative.
            row = conn.execute("UPDATE rival_poly_contest_markets SET next_scope=next_scope+1 "
                               "WHERE asset=? AND horizon=? RETURNING next_scope", params[:2]).fetchone()
            conn.execute("INSERT INTO rival_poly_contest_scopes VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                         (*params, row["next_scope"], stamp.isoformat()))

    def capture(self, notice, forecasts: dict, *, evidence: dict | None = None,
                now: datetime | None = None) -> bool:
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        self.initialize(now=stamp)
        schema = settlement_schema(notice)
        if (schema is None or notice.asset not in ASSETS or notice.horizon not in HORIZONS
                or not checkpoint(notice, stamp)
                or not isinstance(notice.condition_id, str)
                or re.fullmatch(r"0x[0-9a-fA-F]{64}", notice.condition_id) is None):
            return False
        try:
            ub, db = float(notice.up_bid), float(notice.down_bid)
            ua, da = float(notice.up_ask), float(notice.down_ask)
            if not (0 < ub <= ua < 1 and 0 < db <= da < 1):
                return False
            market = (ub + ua) / (ub + ua + db + da)
            clean = {model: (float(p), sha) for model, (p, sha) in forecasts.items()
                     if math.isfinite(float(p)) and 0 <= float(p) <= 1
                     and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)
                     and (model in MODELS or model in LATER_MODELS
                          or model.startswith("pooled:") and model.endswith("@" + sha))}
        except (TypeError, ValueError, AttributeError):
            return False
        rate = getattr(notice, "fee_rate", None)
        def known_cost(value, ask):
            if (rate is None or not math.isfinite(rate) or not 0 <= rate <= 1
                    or value is None or not math.isfinite(value) or not ask <= value < 2):
                return None
            return value
        up_cost = known_cost(notice.up_cost, ua)
        down_cost = known_cost(notice.down_cost, da)
        evidence_record = {
            "slug": notice.slug, "condition_id": notice.condition_id,
            "quote_at": notice.quote_at.isoformat(), "up_bid": ub, "up_ask": ua,
            "down_bid": db, "down_ask": da, "schema": schema,
            "up_token_id": getattr(notice, "up_token_id", None),
            "down_token_id": getattr(notice, "down_token_id", None),
            "fee_rate": rate, "up_cost": up_cost, "down_cost": down_cost,
            "inputs": evidence or {},
            "fee_source_receipt": getattr(notice, "fee_evidence", None),
        }
        verified_cost = _verified_source_cost(evidence_record, stamp)
        raw = json.dumps(evidence_record, sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
        evidence_sha = hashlib.sha256(raw.encode()).hexdigest()
        with self._lock, self.store.connect() as conn:
            for model in clean:
                conn.execute("INSERT INTO rival_poly_contest_models VALUES (?,?) ON CONFLICT DO NOTHING",
                             (model, stamp.isoformat()))
            inserted = conn.execute(
                "INSERT INTO rival_poly_contest_rounds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(slug) DO NOTHING",
                (notice.slug, notice.condition_id, notice.asset, notice.horizon, schema,
                 notice.issued.isoformat(), notice.expires.isoformat(), stamp.isoformat(),
                 notice.quote_at.isoformat(), market, up_cost, down_cost,
                 evidence_sha, raw),
            ).rowcount
            if not inserted:
                return False  # no late model additions, even after a restart
            if verified_cost is not None:
                conn.execute(
                    """INSERT INTO rival_poly_contest_cost_proof
                       (slug,evidence_sha256,source_receipt_sha256,issued_at)
                       VALUES (?,?,?,?) ON CONFLICT(slug) DO NOTHING""",
                    (notice.slug, evidence_sha,
                     verified_cost["source_receipt_sha256"], stamp.isoformat()),
                )
            self._scope_slot(conn, notice, schema, stamp)
            for model, (p, sha) in clean.items():
                self._model_slot(conn, model)
                conn.execute("INSERT INTO rival_poly_contest_forecasts VALUES (?,?,?,?)",
                             (notice.slug, model, p, sha))
        return True

    def call(self, slug: str, model: str) -> dict | None:
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT r.*,f.model,f.probability_up, "
                "CASE WHEN proof.slug IS NULL THEN 0 ELSE 1 END AS cost_source_verified "
                "FROM rival_poly_contest_rounds r "
                "JOIN rival_poly_contest_forecasts f ON f.slug=r.slug "
                "LEFT JOIN rival_poly_contest_cost_proof proof ON proof.slug=r.slug "
                "AND proof.evidence_sha256=r.evidence_sha256 "
                "AND proof.issued_at=r.issued_at "
                "WHERE r.slug=? AND f.model=?",
                (slug, model),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        # A changed persisted cost column must not bypass the fee-source
        # digest merely because the original proof row still exists.
        verified = False
        if row["cost_source_verified"]:
            try:
                raw = json.loads(row["evidence_json"])
                verified = (
                    hashlib.sha256(row["evidence_json"].encode()).hexdigest()
                    == row["evidence_sha256"]
                    and raw.get("up_cost") == row["up_cost"]
                    and raw.get("down_cost") == row["down_cost"]
                    and _verified_source_cost(
                        raw, datetime.fromisoformat(row["issued_at"])) is not None
                )
            except (ValueError, TypeError, KeyError):
                verified = False
        result["cost_source_verified"] = int(verified)
        bet = (implied_bet(float(row["probability_up"]), row["up_cost"], row["down_cost"])
               if verified else None)
        result["direction"] = bet[0] if bet else "WAIT"
        return result

    def display_call(self, slug: str, preferred: str | None) -> dict | None:
        """Pin the first displayed model so a mid-contract promotion cannot flip it."""
        self.initialize()
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_poly_contest_display(slug,model,qualified) "
                "SELECT slug,model,CASE WHEN model=? THEN 1 ELSE 0 END "
                "FROM rival_poly_contest_forecasts WHERE slug=? "
                "ORDER BY CASE model WHEN ? THEN 0 WHEN ? THEN 1 WHEN ? THEN 2 ELSE 3 END,model "
                "LIMIT 1 ON CONFLICT(slug) DO NOTHING", (preferred, slug, preferred, FORMULA, BOOK))
            row = conn.execute("SELECT model,qualified FROM rival_poly_contest_display WHERE slug=?", (slug,)).fetchone()
        result = self.call(slug, row["model"]) if row else None
        if result is not None:
            result["qualified_at_issue"] = bool(row["qualified"])
        return result


    def economic_evidence(self, slug: str, model: str) -> dict:
        """Read-only, exact-token paper-cost and terminal-outcome audit.

        Unverified legacy round receipts remain in existing statistical
        contests but cannot become new source-proven economic evidence.
        Never reconstruct an old source book/fee snapshot from current data.
        """
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT r.*,f.probability_up,o.direction,o.observed_at AS outcome_at,
                          o.resolved_at
                   FROM rival_poly_contest_rounds r
                   JOIN rival_poly_contest_forecasts f ON r.slug=f.slug
                   LEFT JOIN rival_polymarket_ai_outcomes o
                     ON o.slug=r.slug AND o.condition_id=r.condition_id
                   WHERE r.slug=? AND f.model=?""",
                (slug,model),
            ).fetchone()
        base = {"slug": slug, "model": model, "venue": "polymarket",
                "source_matched": False, "executed": False,
                "verified_after_cost_edge": False, "promotion_eligible": False}
        if row is None:
            return {**base, "status": "no_prospective_forecast"}
        try:
            if hashlib.sha256(row["evidence_json"].encode()).hexdigest() != row["evidence_sha256"]:
                return {**base, "status": "stored_market_evidence_changed"}
            raw = json.loads(row["evidence_json"])
            if (raw.get("up_cost") != row["up_cost"]
                    or raw.get("down_cost") != row["down_cost"]):
                return {**base, "status": "stored_market_evidence_changed"}
            if not isinstance(raw.get("fee_source_receipt"), dict):
                return {**base, "status": "missing_issue_time_fee_receipt"}
            quote = _verified_source_cost(raw, datetime.fromisoformat(row["issued_at"]))
            if quote is None:
                return {**base, "status": "source_fee_or_token_mismatch"}
        except (KeyError, ValueError, TypeError, OverflowError):
            return {**base, "status": "unreadable_fee_or_book_receipt"}
        result = {**base,**quote, "source_matched": True,
                  "status":"source_matched_outcome_pending"}
        if (row["direction"] not in ("UP","DOWN")
                or row["resolved_at"] is None or row["outcome_at"] is None
                or row["resolved_at"] < row["expires_at"]
                or row["outcome_at"] < row["resolved_at"]):
            return result
        p=float(row["probability_up"])
        bet=implied_bet(p, row["up_cost"],row["down_cost"])
        if bet is None:
            return {**result, "status": "source_matched_no_paper_trade",
                    "official_outcome": row["direction"]}
        side,_,cost=bet
        net=float(side==row["direction"])-cost-STRESS
        return {**result, "status":"source_matched_paper_outcome",
                "side":side, "official_outcome":row["direction"],
                "net_after_model_fee_and_stress_per_share":net,
                "estimated_fee_and_slippage_only":True}



def _log_capital(logs: list[float]) -> float:
    peak = max(logs)
    return peak + math.log(sum(math.exp(x-peak) for x in logs)/len(logs))


def _update(logs: list[float], value: float, downside: float) -> None:
    """Fixed mixture of nonnegative betting supermartingales.

    Under E[value | information before this outcome] <= 0, each factor
    1 + fraction*value/downside has conditional expectation <= 1. The
    downside is known at issuance. Mixing capital, not picking the best
    fraction after outcomes, preserves validity at arbitrary stopping times.
    """
    if downside <= 0:
        return
    for i, fraction in enumerate(BET_FRACTIONS):
        logs[i] += math.log1p(fraction*value/downside)


def _test_alpha(model: str, model_slots: dict, scope_index: int) -> float:
    # Half the lifetime model budget is shared equally by the four declared
    # algorithms; half is summably reserved for future artifact identities.
    if model in MODELS:
        weight = .5/len(MODELS)
    else:
        index = model_slots.get(model)
        if not index:
            return 0.
        weight = .5/(index*(index+1))
    return ALPHA*weight/(len(ASSETS)*len(HORIZONS)*scope_index*(scope_index+1))


def _rounds(store, asset, horizon, start, end):
    """Keyset pages bound RAM, including when months of evidence accumulate.

    Each page reads its rounds with one indexed keyset query, then fetches
    the page's forecasts, outcomes and cost proofs with batched primary-key
    lookups. The previous single statement joined all three tables per page;
    the planner answered with a fresh sequential scan and hash join of every
    joined table on every page (52k forecast rows, 42k outcome rows and the
    proof table, ~35 times per league pass), which is what put
    ``model_league._rounds`` on the slow-operation ledger at 2-4 s a page.
    The rows yielded, their order and every value are unchanged: the joins
    are primary-key lookups (at most one proof and one outcome per slug),
    reassembled here in the page's (expires_at, slug) order.
    """
    cursor = start.isoformat(), ""
    while True:
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT slug,condition_id,schema_key,opens_at,issued_at,expires_at,"
                "market_up,up_cost,down_cost,evidence_sha256,evidence_json "
                "FROM rival_poly_contest_rounds "
                "WHERE asset=? AND horizon=? AND issued_at>=? AND issued_at<expires_at "
                "AND expires_at<=? AND (expires_at>? OR (expires_at=? AND slug>?)) "
                "ORDER BY expires_at,slug LIMIT 500",
                (asset, horizon, start.isoformat(), end.isoformat(), cursor[0], cursor[0], cursor[1]),
            ).fetchall()
            if not rows:
                return
            slugs = [r["slug"] for r in rows]
            forecasts: dict[str, list] = {}
            outcomes: dict[str, dict] = {}
            proofs: dict[str, dict] = {}
            for i in range(0, len(slugs), 200):
                part = slugs[i:i + 200]
                marks = ",".join("?" * len(part))
                for r in conn.execute(
                        f"SELECT slug,model,probability_up FROM rival_poly_contest_forecasts "
                        f"WHERE slug IN ({marks}) ORDER BY slug,model", part).fetchall():
                    forecasts.setdefault(r["slug"], []).append(r)
                for r in conn.execute(
                        f"SELECT slug,condition_id,direction,observed_at,resolved_at "
                        f"FROM rival_polymarket_ai_outcomes WHERE slug IN ({marks})",
                        part).fetchall():
                    outcomes[r["slug"]] = r
                for r in conn.execute(
                        f"SELECT slug,evidence_sha256,issued_at "
                        f"FROM rival_poly_contest_cost_proof WHERE slug IN ({marks})",
                        part).fetchall():
                    proofs[r["slug"]] = r
        for page_row in rows:
            row = dict(page_row)
            del row["condition_id"]
            outcome = outcomes.get(page_row["slug"])
            if outcome is not None and outcome["condition_id"] == page_row["condition_id"]:
                row["direction"] = outcome["direction"]
                row["outcome_at"] = outcome["observed_at"]
                row["resolved_at"] = outcome["resolved_at"]
            else:
                row["direction"] = row["outcome_at"] = row["resolved_at"] = None
            proof = proofs.get(page_row["slug"])
            row["source_proven"] = int(
                proof is not None
                and proof["evidence_sha256"] == page_row["evidence_sha256"]
                and proof["issued_at"] == page_row["issued_at"])
            group = forecasts.get(page_row["slug"], [])
            row["model"] = group[0]["model"] if group else None
            row["probability_up"] = group[0]["probability_up"] if group else None
            if row["source_proven"]:
                try:
                    raw = json.loads(row["evidence_json"])
                    row["source_proven"] = int(
                        hashlib.sha256(row["evidence_json"].encode()).hexdigest()
                        == row["evidence_sha256"]
                        and raw.get("up_cost") == row["up_cost"]
                        and raw.get("down_cost") == row["down_cost"]
                        and _verified_source_cost(
                            raw, datetime.fromisoformat(row["issued_at"])) is not None
                    )
                except (ValueError, TypeError, KeyError):
                    row["source_proven"] = 0
            yield row, {r["model"]: float(r["probability_up"]) for r in group
                        if r["model"] is not None}
            cursor = row["expires_at"], row["slug"]


def league(store, *, now: datetime | None = None) -> dict:
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    Contest(store).initialize(now=stamp)
    result = {(a, h): {"models": [], "champion": None, "scopes": {}}
              for a in ASSETS for h in HORIZONS}
    with store.connect() as conn:
        start = datetime.fromisoformat(conn.execute(
            "SELECT started_at FROM rival_poly_contest_policies WHERE policy=?", (POLICY,)
        ).fetchone()["started_at"])
        enrolled = {r["model"]: datetime.fromisoformat(r["enrolled_at"]) for r in conn.execute(
            "SELECT model,enrolled_at FROM rival_poly_contest_models WHERE enrolled_at<=?",
            (stamp.isoformat(),)).fetchall()}
        slots = {r["model"]: int(r["id"]) for r in conn.execute(
            "SELECT id,model FROM rival_poly_contest_model_slots").fetchall()}
        scopes = {(r["asset"], int(r["horizon"]), r["schema_key"]): dict(r)
                  for r in conn.execute("SELECT * FROM rival_poly_contest_scopes").fetchall()}
    stats = {}
    for asset in ASSETS:
        for horizon in HORIZONS:
            for row, predictions in _rounds(store, asset, horizon, start, stamp):
                schema = row["schema_key"]
                for model, p in predictions.items():
                    if model not in enrolled or datetime.fromisoformat(row["issued_at"]) < enrolled[model]:
                        continue
                    key = asset, horizon, schema, model
                    state = stats.setdefault(key, {
                        "contracts": 0, "seen": 0, "trades": 0, "priced": 0,
                        "gain": 0., "profit": 0.,
                        "brier_logs": [0.]*len(BET_FRACTIONS), "net_logs": [0.]*len(BET_FRACTIONS),
                        "last_expiry": None, "blocked": None,
                    })
                    if state["blocked"]:
                        continue
                    # Consume only a chronological resolved prefix. Selecting
                    # the quickly resolved winners would invalidate the test.
                    if (row["direction"] not in ("UP", "DOWN") or row["outcome_at"] is None
                            or row["resolved_at"] is None or row["resolved_at"] < row["expires_at"]
                            or row["outcome_at"] < row["resolved_at"] or row["outcome_at"] > stamp.isoformat()):
                        state["blocked"] = "Waiting for an earlier contract settlement"
                        continue
                    if state["last_expiry"] and row["opens_at"] < state["last_expiry"]:
                        state["blocked"] = "Overlapping contracts need review"
                        continue
                    # Missing provenance is determined BEFORE the outcome.
                    # It never contributes to Brier significance or paper P&L.
                    # Keep the missed contracts in the coverage denominator.
                    state["seen"] += 1
                    state["last_expiry"] = row["expires_at"]
                    if not row["source_proven"]:
                        continue
                    m = float(row["market_up"])
                    if not (math.isfinite(p) and math.isfinite(m) and 0 <= p <= 1 and 0 <= m <= 1):
                        state["blocked"] = "Invalid forecast receipt"
                        continue
                    y = float(row["direction"] == "UP")
                    gain = (m-y)**2 - (p-y)**2
                    # Exact Brier downside is known from the two probabilities.
                    # This avoids the unnecessary [-1,1] worst-case range.
                    downside = -min(m*m-p*p, (1-m)**2-(1-p)**2)
                    _update(state["brier_logs"], gain, downside)
                    bet = implied_bet(p, row["up_cost"], row["down_cost"])
                    profit = 0.
                    if bet is not None:
                        side, _, cost = bet
                        profit = float(row["direction"] == side)-cost-STRESS
                        _update(state["net_logs"], profit, cost+STRESS)
                        state["trades"] += 1
                    state["contracts"] += 1
                    state["priced"] += row["up_cost"] is not None and row["down_cost"] is not None
                    state["gain"] += gain
                    state["profit"] += profit
                    state["last_expiry"] = row["expires_at"]
    for (asset, horizon, schema, model), state in stats.items():
        n = state["contracts"]
        scope_meta = scopes.get((asset, horizon, schema))
        since = max(start, enrolled[model], datetime.fromisoformat(scope_meta["started_at"])) if scope_meta else start
        expected = max(1, int((stamp-since).total_seconds()/(horizon*60))-1)
        coverage = min(1., n/expected)
        cost_coverage = state["priced"]/n if n else 0.
        source_coverage = n/state["seen"] if state["seen"] else 0.
        index = int(scope_meta["test_index"]) if scope_meta else None
        alpha = _test_alpha(model, slots, index) if index else 0.
        log_e = min(_log_capital(state["brier_logs"]), _log_capital(state["net_logs"]))
        fresh = (state["last_expiry"] is not None and stamp-datetime.fromisoformat(
            state["last_expiry"]) <= timedelta(minutes=max(120, 2*horizon)))
        valid = (not state["blocked"] and fresh and n >= MIN_CONTRACTS
                 and state["trades"] >= MIN_TRADES and coverage >= MIN_COVERAGE
                 and cost_coverage >= MIN_COVERAGE
                 and source_coverage >= MIN_COVERAGE
                 and state["gain"] > 0 and state["profit"] > 0)
        significant = bool(valid and alpha > 0 and log_e >= -math.log(alpha))
        item = {"model": model, "label": label(model), "contracts": n,
                "observed_contracts": state["seen"],
                "unverified_cost_contracts": state["seen"] - n,
                "source_cost_coverage": source_coverage,
                "trades": state["trades"], "coverage": coverage, "cost_coverage": cost_coverage,
                "improvement": state["gain"]/n if n else 0.,
                "net_per_contract": state["profit"]/n if n else 0.,
                "log_e": log_e, "alpha": alpha, "significant": significant,
                "blocked": state["blocked"], "schema": schema}
        scope = result[asset, horizon]["scopes"].setdefault(schema, {"models": [], "champion": None})
        scope["models"].append(item)
        result[asset, horizon]["models"].append(item)
    for entry in result.values():
        for scope in entry["scopes"].values():
            scope["models"].sort(key=lambda x: x["model"])
            winners = sorted((x for x in scope["models"] if x["significant"]),
                             key=lambda x: (-x["improvement"], x["model"]))
            scope["champion"] = winners[0]["model"] if winners else None
    return {"markets": result, "tests": max(12*len(enrolled), len(stats)), "alpha": ALPHA,
            "computed_at": stamp, "started_at": start, "policy": POLICY,
            "valid_until": stamp+timedelta(minutes=20)}


def league_text(entry: dict | None, *, asset: str, horizon: int) -> str:
    """Plain words (Nov 11): who, if anyone, beat Polymarket's own price."""
    champion = entry.get("champion") if entry else None
    models = entry.get("models", []) if entry else []
    if champion:
        best = next((m for m in models if m["model"] == champion), None)
        counts = (f" on {best['contracts']:,} contracts ({best['trades']:,} practice entries)"
                  if best else "")
        return (f"**{label(champion)}** beat Polymarket's own price{counts} and stayed ahead "
                "after fees. Practice results; real fills aren't verified.")
    progress = max(models, key=lambda m: m["contracts"], default=None)
    if progress:
        detail = (f" Closest: {progress['contracts']:,}/{MIN_CONTRACTS} contracts graded, "
                  f"{progress['trades']:,}/{MIN_TRADES} practice entries priced, "
                  f"{progress['coverage']:.0%} verified time coverage, "
                  f"{progress['source_cost_coverage']:.0%} source-proven quotes "
                  f"(needs {MIN_COVERAGE:.0%}). "
                  + (progress.get("blocked") or "It hasn't passed the test yet."))
    else:
        detail = " No graded contracts yet."
    return (f"**No model beats Polymarket's price here yet** ({asset} {horizon}m).{detail} "
            "Test calls stay visible; alerts start only after a model passes.")