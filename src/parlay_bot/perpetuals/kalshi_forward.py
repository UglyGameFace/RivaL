"""Kalshi-only immutable forward model evidence.

An official public Kalshi market quote is never a Polymarket probability.
Training uses only previously verified *settled* Kalshi contract outcomes.
No auto-trading or model promotion is permitted by this module.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.contract_fee_evidence import kalshi_taker_paper_fee
from parlay_bot.research.probability_evidence import binary_outcome_evidence

MODEL = "kalshi-online-logit-shadow-v1"
MIN_TRAINED = 100
MIN_PROSPECTIVE = 150
MIN_DAYS = 21
# Corrected gain leg (Nov 29 effect-size derivation, as in
# governance.py): the old 0.005 minimum demanded a ~7.07pp corrected
# bias (Murphy identity: correcting bias b gains exactly b^2 in
# expected Brier) against measured 1-3pp biases. The leg is now
# positivity of the paired Brier gain; significance is supplied by
# the day-block lower bound and the positive-day-share rule in the
# per-series research gate below.
MIN_BRIER_GAIN = 0.0


def _iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Kalshi timestamps need a timezone")
    return value.astimezone(UTC).isoformat()


def _sigmoid(value: float) -> float:
    value = max(-35.0, min(35.0, value))
    return 1.0 / (1.0 + math.exp(-value))


def _market_features(market, observed_at: datetime) -> tuple[float, tuple[float, ...]]:
    if (
        market.yes_ask is None or market.no_ask is None
        or not all(
            math.isfinite(x) and 0 < x < 1
            for x in (market.yes_ask, market.no_ask)
        )
    ):
        raise ValueError("Kalshi market needs BOTH real ask quotes")
    to_close = (market.close_time - observed_at).total_seconds()
    if not 0 < to_close <= 60 * 60 * 24 * 90:
        raise ValueError("Kalshi market close must be in the future")
    implied_yes = market.yes_ask / (market.yes_ask + market.no_ask)
    # Exact quote probabilities are a benchmark, not a trained predictor.
    return implied_yes, (
        implied_yes - .5,
        max(-.5, min(.5, market.yes_ask + market.no_ask - 1)),
        min(1., to_close / (24 * 3600)),
    )


class KalshiForwardResearch:
    """Persist one first quote and one genuine settled result per contract."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._ready = False

    def initialize(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            with self.store.connect() as conn:
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS rival_kalshi_forward (
                        ticker TEXT PRIMARY KEY,
                        asset TEXT NOT NULL,
                        series_ticker TEXT NOT NULL,
                        close_at TEXT NOT NULL,
                        issued_at TEXT NOT NULL,
                        first_quote_sha256 TEXT NOT NULL,
                        market_rules_sha256 TEXT NOT NULL,
                        features_json TEXT NOT NULL,
                        baseline_yes DOUBLE PRECISION NOT NULL,
                        yes_ask DOUBLE PRECISION NOT NULL,
                        no_ask DOUBLE PRECISION NOT NULL,
                        candidate_yes DOUBLE PRECISION,
                        candidate_weights_sha256 TEXT,
                        candidate_training_labels INTEGER,
                        result TEXT,
                        settlement_at TEXT,
                        verified_at TEXT,
                        settlement_evidence_sha256 TEXT,
                        learned_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_kalshi_pending
                        ON rival_kalshi_forward (result, close_at);
                    CREATE TABLE IF NOT EXISTS rival_kalshi_book_evidence (
                        ticker TEXT PRIMARY KEY,
                        observed_at TEXT NOT NULL,
                        yes_ask_depth DOUBLE PRECISION NOT NULL,
                        no_ask_depth DOUBLE PRECISION NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rival_kalshi_settlement_checks (
                        ticker TEXT PRIMARY KEY,
                        checked_at TEXT NOT NULL
                    );
                    -- Immutable, exact public-book receipt for NEW quotes.
                    -- No retrospective "proof" for historical summary rows.
                    CREATE TABLE IF NOT EXISTS rival_kalshi_quote_receipts (
                        ticker TEXT PRIMARY KEY,
                        series_ticker TEXT NOT NULL,
                        issued_at TEXT NOT NULL,
                        book_received_at TEXT NOT NULL,
                        book_transport_sha256 TEXT NOT NULL,
                        market_rules_sha256 TEXT NOT NULL,
                        yes_ask DOUBLE PRECISION NOT NULL,
                        no_ask DOUBLE PRECISION NOT NULL,
                        yes_depth DOUBLE PRECISION NOT NULL,
                        no_depth DOUBLE PRECISION NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_kalshi_quote_recent
                        ON rival_kalshi_quote_receipts(series_ticker,issued_at);
                    -- Only NEW, official, same-event and prior-to-issue fee
                    -- metadata can be bound to a frozen research forecast.
                    CREATE TABLE IF NOT EXISTS rival_kalshi_fee_receipts (
                        ticker TEXT PRIMARY KEY,
                        series_ticker TEXT NOT NULL,
                        event_ticker TEXT NOT NULL,
                        received_at TEXT NOT NULL,
                        issued_at TEXT NOT NULL,
                        fee_type TEXT NOT NULL,
                        fee_multiplier DOUBLE PRECISION NOT NULL,
                        fee_receipt_sha256 TEXT NOT NULL,
                        market_rules_sha256 TEXT NOT NULL,
                        book_receipt_sha256 TEXT NOT NULL,
                        source_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS rival_kalshi_shadow_weights (
                        asset TEXT NOT NULL,
                        series_ticker TEXT NOT NULL,
                        model_version TEXT NOT NULL,
                        weights_json TEXT NOT NULL,
                        weights_sha256 TEXT NOT NULL,
                        updates INTEGER NOT NULL,
                        trained_at TEXT NOT NULL,
                        PRIMARY KEY(asset,series_ticker)
                    );
                """)
            self._ready = True

    def observe(self, *, asset: str, market, at: datetime) -> bool:
        """First quote frozen forever. No invalid or incomplete ask becomes data."""
        if asset not in ("BTC", "ETH", "SOL", "XRP"):
            raise ValueError("unrecognized Kalshi asset")
        series = getattr(market, "series_ticker", None)
        if (
            re.fullmatch(r"[A-Z0-9-]{2,110}", market.ticker) is None
            or not isinstance(series, str)
            or re.fullmatch(r"[A-Z0-9-]{2,80}", series) is None
            or not market.ticker.startswith(series + "-")
        ):
            raise ValueError("unverified Kalshi market/series identity")
        if not market.rules or market.rules == "Rules not verified":
            return False
        # Market-summary prices and one-sided/empty books do not prove a
        # counterparty could actually supply either contract at that ask.
        if (
            getattr(market, "quote_source", None) != "orderbook"
            or any(
                not isinstance(size, (float, int)) or isinstance(size, bool)
                or not math.isfinite(size) or size <= 0
                for size in (getattr(market, "yes_ask_size", None),
                             getattr(market, "no_ask_size", None))
            )
        ):
            return False
        stamp = _iso(at)
        _iso(market.close_time)
        book_at = getattr(market, "book_observed_at", None)
        book_digest = getattr(market, "book_receipt_sha256", None)
        if (book_at is None) != (book_digest is None):
            return False
        if book_at is not None:
            # The timestamp of the response is independent of later model
            # inference. Never backdate the model when the study worker lags.
            received = _iso(book_at)
            if (not 0 <= (at-book_at).total_seconds() <= 25
                    or not isinstance(book_digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", book_digest) is None):
                return False
        else:
            received = None  # legacy/manual quotes: not execution-proven
        baseline, features = _market_features(market, at)
        payload = json.dumps({
            "ticker": market.ticker, "asset": asset, "issued_at": stamp,
            "closes": _iso(market.close_time), "yes_ask": market.yes_ask,
            "no_ask": market.no_ask, "rules": market.rules,
            "yes_depth": market.yes_ask_size, "no_depth": market.no_ask_size,
            "book_received_at": received, "book_transport_sha256": book_digest,
        }, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode()).hexdigest()
        rules_sha = hashlib.sha256(market.rules.encode()).hexdigest()
        self.initialize()
        with self._lock, self.store.connect() as conn:
            zero = json.dumps([0., 0., 0., 0.])
            conn.execute(
                """INSERT INTO rival_kalshi_shadow_weights
                   (asset,series_ticker,model_version,weights_json,
                    weights_sha256,updates,trained_at)
                   VALUES (?,?,?,?,?,0,?) ON CONFLICT DO NOTHING""",
                (asset, series, MODEL, zero,
                 hashlib.sha256(zero.encode()).hexdigest(), stamp),
            )
            state = conn.execute(
                "SELECT * FROM rival_kalshi_shadow_weights "
                "WHERE asset=? AND series_ticker=?",
                (asset,series),
            ).fetchone()
            weights = json.loads(state["weights_json"])
            if (
                len(weights) != 4 or not all(math.isfinite(v) for v in weights)
                or hashlib.sha256(state["weights_json"].encode()).hexdigest()
                   != state["weights_sha256"]
            ):
                raise ValueError("Kalshi challenger state corrupt")
            trained = int(state["updates"])
            candidate = (
                _sigmoid(sum(w * f for w, f in zip(weights, (1., *features))))
                if trained >= MIN_TRAINED else None
            )
            count = conn.execute(
                """INSERT INTO rival_kalshi_forward
                   (ticker,asset,series_ticker,close_at,issued_at,first_quote_sha256,
                    market_rules_sha256,features_json,baseline_yes,
                    yes_ask,no_ask,candidate_yes,candidate_weights_sha256,
                    candidate_training_labels)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ticker) DO NOTHING""",
                (market.ticker, asset, series, _iso(market.close_time),
                 stamp, digest,
                 rules_sha, json.dumps(features), baseline,
                 market.yes_ask, market.no_ask, candidate,
                 state["weights_sha256"] if candidate is not None else None,
                 trained if candidate is not None else None),
            )
            if count.rowcount == 1:
                conn.execute(
                    """INSERT INTO rival_kalshi_book_evidence
                       (ticker,observed_at,yes_ask_depth,no_ask_depth)
                       VALUES (?,?,?,?) ON CONFLICT(ticker) DO NOTHING""",
                    (market.ticker, received or stamp,
                     market.yes_ask_size, market.no_ask_size),
                )
                if received is not None:
                    conn.execute(
                        """INSERT INTO rival_kalshi_quote_receipts
                           (ticker,series_ticker,issued_at,book_received_at,
                            book_transport_sha256,market_rules_sha256,
                            yes_ask,no_ask,yes_depth,no_depth)
                           VALUES (?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(ticker) DO NOTHING""",
                        (market.ticker,series,stamp,received,book_digest,
                         rules_sha,market.yes_ask,market.no_ask,
                         market.yes_ask_size,market.no_ask_size),
                    )
            if count.rowcount == 1 and received is not None:
                fee = getattr(market, "fee_evidence", None)
                event = getattr(market, "event_ticker", None)
                if (isinstance(fee, dict)
                        and fee.get("status") == "fee_metadata_verified"
                        and isinstance(event, str)
                        and isinstance(fee.get("source"), dict)
                        and fee["source"].get("event_ticker") == event
                        and fee["source"].get("series_ticker") == series):
                    from parlay_bot.perpetuals.contract_fee_evidence import _date

                    checked = _date(fee["source"].get("received_at"))
                    digest = fee.get("receipt_sha256")
                    ft, mult = fee.get("fee_type"), fee.get("fee_multiplier")
                    if (checked is not None
                            and 0 <= (at-checked).total_seconds() <= 25
                            and isinstance(digest, str)
                            and re.fullmatch(r"[0-9a-f]{64}", digest)
                            and ft in ("quadratic", "quadratic_with_maker_fees",
                                       "quadratic_with_combo_maker_fees")
                            and isinstance(mult, (float, int))
                            and not isinstance(mult, bool)
                            and math.isfinite(mult) and 0 <= mult <= 10):
                        conn.execute(
                            """INSERT INTO rival_kalshi_fee_receipts
                               (ticker,series_ticker,event_ticker,received_at,
                                issued_at,fee_type,fee_multiplier,fee_receipt_sha256,
                                market_rules_sha256,book_receipt_sha256,source_json)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(ticker) DO NOTHING""",
                            (market.ticker,series,event,checked.isoformat(),stamp,
                             ft,mult,digest,rules_sha,book_digest,
                             json.dumps(fee["source"],sort_keys=True)),
                        )
            return count.rowcount == 1

    def pending(self, *, now: datetime, limit: int = 2) -> tuple[str, ...]:
        if not 1 <= limit <= 5:
            raise ValueError("Kalshi settlement checks must stay bounded")
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT f.ticker FROM rival_kalshi_forward f
                   LEFT JOIN rival_kalshi_settlement_checks c
                     ON c.ticker=f.ticker
                   WHERE f.result IS NULL AND f.close_at<=?
                     AND (c.checked_at IS NULL OR c.checked_at<=?)
                   ORDER BY COALESCE(c.checked_at,f.close_at),f.close_at
                   LIMIT ?""",
                (_iso(now), _iso(now - timedelta(minutes=3)), limit),
            ).fetchall()
        return tuple(row["ticker"] for row in rows)

    def mark_settlement_check(self, *, ticker: str, at: datetime) -> bool:
        """Fair persistent polling; an unfinalized old market can't starve others."""
        self.initialize()
        with self._lock, self.store.connect() as conn:
            found = conn.execute(
                "SELECT ticker FROM rival_kalshi_forward "
                "WHERE ticker=? AND result IS NULL", (ticker,),
            ).fetchone()
            if found is None:
                return False
            conn.execute(
                """INSERT INTO rival_kalshi_settlement_checks (ticker,checked_at)
                   VALUES (?,?)
                   ON CONFLICT(ticker) DO UPDATE SET checked_at=excluded.checked_at""",
                (ticker, _iso(at)),
            )
            return True

    def settle(self, *, ticker: str, payload: object, checked_at: datetime) -> bool:
        """Only an actual official settled YES/NO receipt becomes a label."""
        now = _iso(checked_at)
        if not isinstance(payload, dict) or not isinstance(payload.get("market"), dict):
            raise TypeError("missing official Kalshi market payload")
        market = payload["market"]
        if (
            market.get("ticker") != ticker
            or market.get("status") not in ("settled", "finalized")
        ):
            return False
        result = market.get("result")
        if result not in ("yes", "no"):
            return False  # no void/pending/ambiguous winner substitutions
        settlement_at = market.get("settlement_ts")
        if not isinstance(settlement_at, str):
            return False
        try:
            settled = datetime.fromisoformat(settlement_at)
            settled_at = _iso(settled)
        except ValueError:
            return False
        if settled_at > now:
            return False
        self.initialize()
        with self._lock, self.store.connect() as conn:
            original = conn.execute(
                "SELECT * FROM rival_kalshi_forward WHERE ticker=?",
                (ticker,),
            ).fetchone()
            if original is None:
                return False
            if original["result"] is not None:
                if original["result"] != result:
                    raise ValueError("Kalshi settled result changed")
                return False
            # No future data leakage or forced early resolution.
            if settled_at < original["close_at"] or settled_at <= original["issued_at"]:
                return False
            receipt = json.dumps({
                "ticker": ticker, "status": market["status"],
                "result": result, "settlement_ts": settlement_at,
            }, sort_keys=True, separators=(",", ":"))
            receipt_hash = hashlib.sha256(receipt.encode()).hexdigest()
            # Legacy summary-price rows lack executable book provenance.
            # Keep their official result but never update model weights.
            book_verified = conn.execute(
                "SELECT 1 FROM rival_kalshi_book_evidence WHERE ticker=?",
                (ticker,),
            ).fetchone() is not None
            conn.execute(
                """UPDATE rival_kalshi_forward
                   SET result=?,settlement_at=?,verified_at=?,
                       settlement_evidence_sha256=?,learned_at=?
                   WHERE ticker=? AND result IS NULL""",
                (result, settled_at, now, receipt_hash,
                 now if book_verified else None, ticker),
            )
            if not book_verified:
                return True
            asset = original["asset"]
            series = original["series_ticker"]
            suffix = " FOR UPDATE" if self.store.database.backend == "postgres" else ""
            state = conn.execute(
                "SELECT * FROM rival_kalshi_shadow_weights "
                "WHERE asset=? AND series_ticker=?" + suffix,
                (asset,series),
            ).fetchone()
            weights = json.loads(state["weights_json"])
            features = json.loads(original["features_json"])
            label = int(result == "yes")
            error = label - _sigmoid(
                sum(w * f for w, f in zip(weights, (1., *features)))
            )
            for i, feature in enumerate((1., *features)):
                weights[i] += .02 * (
                    error * feature - (.002 * weights[i] if i else 0)
                )
            encoded = json.dumps(weights)
            conn.execute(
                """UPDATE rival_kalshi_shadow_weights SET
                   weights_json=?,weights_sha256=?,updates=updates+1,trained_at=?
                   WHERE asset=? AND series_ticker=?""",
                (encoded, hashlib.sha256(encoded.encode()).hexdigest(),
                 now, asset, series),
            )
            return True

    def executable_quote_evidence(self, *, ticker: str, quantity: float = 10.0) -> dict:
        """Audit one exact contract, without claiming a fill or after-fee edge.

        Real public order books provide *top level* capacity. A valid 10-share
        first quote can demonstrate top-of-book depth, not lasting execution
        liquidity. Fee schedule, possible event overrides and actual fills
        remain unknown until separately source verified. Never substitute a
        historic market-summary ask or an unrelated market's outcome.
        """
        if (not isinstance(quantity, (float, int)) or isinstance(quantity, bool)
                or not math.isfinite(quantity) or quantity <= 0):
            raise ValueError("positive requested quantity required")
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT f.ticker,f.asset,f.series_ticker,f.issued_at,
                          f.market_rules_sha256,f.yes_ask,f.no_ask,
                          f.result,f.settlement_evidence_sha256,
                          b.observed_at AS book_at,
                          b.yes_ask_depth,b.no_ask_depth,
                          r.book_received_at,r.issued_at AS receipt_issued_at,
                          r.book_transport_sha256,r.market_rules_sha256 AS receipt_rules,
                          r.yes_ask AS receipt_yes_ask,r.no_ask AS receipt_no_ask,
                          r.yes_depth AS receipt_yes_depth,
                          r.no_depth AS receipt_no_depth,
                          x.event_ticker AS fee_event_ticker,
                          x.series_ticker AS fee_series_ticker,
                          x.received_at AS fee_received_at,
                          x.issued_at AS fee_issued_at,
                          x.fee_type,x.fee_multiplier,x.fee_receipt_sha256,
                          x.market_rules_sha256 AS fee_rules,
                          x.book_receipt_sha256 AS fee_book_hash,
                          x.source_json AS fee_source_json
                   FROM rival_kalshi_forward f
                   LEFT JOIN rival_kalshi_book_evidence b ON b.ticker=f.ticker
                   LEFT JOIN rival_kalshi_quote_receipts r ON r.ticker=f.ticker
                   LEFT JOIN rival_kalshi_fee_receipts x ON x.ticker=f.ticker
                   WHERE f.ticker=?""", (ticker,),
            ).fetchone()
        default = {
            "ticker": ticker, "quantity": quantity,
            "verified_after_cost": False, "executed_trade": False,
            "fee_schedule_verified": False, "exchange_signed_book": False,
            "research_only": True,
        }
        if row is None:
            return {**default, "status": "contract_not_observed"}
        if row["book_received_at"] is None:
            return {**default, "status": "no_timestamped_book_receipt"}
        try:
            issued = datetime.fromisoformat(row["issued_at"])
            received = datetime.fromisoformat(row["book_received_at"])
            delay = (issued-received).total_seconds()
            sha = row["book_transport_sha256"]
            matching = (
                0 <= delay <= 25
                and row["receipt_issued_at"] == row["issued_at"]
                and row["book_at"] == row["book_received_at"]
                and row["receipt_rules"] == row["market_rules_sha256"]
                and row["receipt_yes_ask"] == row["yes_ask"]
                and row["receipt_no_ask"] == row["no_ask"]
                and row["receipt_yes_depth"] == row["yes_ask_depth"]
                and row["receipt_no_depth"] == row["no_ask_depth"]
                and isinstance(sha, str)
                and re.fullmatch(r"[0-9a-f]{64}", sha) is not None
                and issued.utcoffset() is not None
                and received.utcoffset() is not None
            )
        except (TypeError, ValueError):
            matching = False
        if not matching:
            return {**default, "status": "book_source_mismatch"}
        depth_yes = float(row["yes_ask_depth"])
        depth_no = float(row["no_ask_depth"])
        enough_yes = depth_yes >= quantity
        enough_no = depth_no >= quantity
        fee_verified = False
        fee_results = {}
        if row["fee_received_at"] is not None:
            try:
                fee_at = datetime.fromisoformat(row["fee_received_at"])
                src = json.loads(row["fee_source_json"])
                from parlay_bot.perpetuals.contract_fee_evidence import _hash

                fee_verified = (
                    fee_at.utcoffset() is not None
                    and 0 <= (issued-fee_at).total_seconds() <= 25
                    and row["fee_issued_at"] == row["issued_at"]
                    and row["fee_series_ticker"] == row["series_ticker"]
                    and row["fee_rules"] == row["market_rules_sha256"]
                    and row["fee_book_hash"] == row["book_transport_sha256"]
                    and isinstance(src, dict)
                    and src.get("fee_type") == row["fee_type"]
                    and src.get("event_ticker") == row["fee_event_ticker"]
                    and src.get("series_ticker") == row["series_ticker"]
                    and src.get("fee_multiplier") == row["fee_multiplier"]
                    and _hash(src) == row["fee_receipt_sha256"]
                )
                if fee_verified:
                    fee_results = {
                        "fee_type": row["fee_type"],
                        "fee_multiplier": row["fee_multiplier"],
                        "fee_evidence_received_at": row["fee_received_at"],
                        "fee_receipt_sha256": row["fee_receipt_sha256"],
                        "fee_event_ticker": row["fee_event_ticker"],
                    }
                    if enough_yes:
                        fee_results["yes_paper_fee"] = kalshi_taker_paper_fee(
                            price=float(row["yes_ask"]), quantity=quantity,
                            fee_type=row["fee_type"],
                            multiplier=float(row["fee_multiplier"]))
                    if enough_no:
                        fee_results["no_paper_fee"] = kalshi_taker_paper_fee(
                            price=float(row["no_ask"]), quantity=quantity,
                            fee_type=row["fee_type"],
                            multiplier=float(row["fee_multiplier"]))
            except (TypeError, ValueError, OverflowError):
                fee_verified = False
        status = ("insufficient_top_book_depth" if not (enough_yes or enough_no)
                  else "fee_source_mismatch" if row["fee_received_at"] and not fee_verified
                  else "fee_metadata_verified_paper_estimate" if fee_verified
                  else "fee_schedule_unverified")
        return {
            **default, "status": status,
            "fee_schedule_verified": fee_verified,
            **fee_results,
            "venue": "kalshi", "asset": row["asset"],
            "series_ticker": row["series_ticker"],
            "yes_ask": float(row["yes_ask"]), "no_ask": float(row["no_ask"]),
            "yes_depth": depth_yes, "no_depth": depth_no,
            "yes_side_depth_sufficient": enough_yes,
            "no_side_depth_sufficient": enough_no,
            "book_received_at": row["book_received_at"],
            "model_issued_at": row["issued_at"],
            "book_transport_sha256": row["book_transport_sha256"],
            "market_rules_sha256": row["market_rules_sha256"],
            "settlement_receipt_present": (
                row["result"] in ("yes", "no")
                and isinstance(row["settlement_evidence_sha256"], str)),
            "fee_blocker": (
                "Model fee estimated, but account rounding, fee waivers, actual "
                "fills and rebates are not verified." if fee_verified else
                "Official series/event fee type, multiplier or scheduled "
                "changes are missing for this exact first quote."),
        }

    def contract_preview(self, *, asset: str, market) -> dict | None:
        """Read only the already-frozen candidate for this exact Kalshi contract.

        A shadow model is never an approved or executable trade call. A model
        trained after this first issuance cannot rewrite this prediction.
        """
        if asset not in ("BTC", "ETH", "SOL", "XRP"):
            raise ValueError("unrecognized Kalshi asset")
        series = getattr(market, "series_ticker", None)
        if (
            not isinstance(series, str)
            or not market.ticker.startswith(series + "-")
            or getattr(market, "quote_source", None) != "orderbook"
            or not all(
                isinstance(size, (int, float)) and not isinstance(size, bool)
                and math.isfinite(size) and size > 0
                for size in (getattr(market, "yes_ask_size", None),
                             getattr(market, "no_ask_size", None))
            )
        ):
            return None
        if not isinstance(market.rules, str) or not market.rules.strip():
            return None
        self.initialize()
        with self.store.connect() as conn:
            row = conn.execute(
                """SELECT asset,series_ticker,issued_at,close_at,market_rules_sha256,
                          baseline_yes,candidate_yes,candidate_weights_sha256,
                          candidate_training_labels
                   FROM rival_kalshi_forward WHERE ticker=? AND asset=?
                     AND series_ticker=?
                     AND EXISTS (
                       SELECT 1 FROM rival_kalshi_book_evidence b
                       WHERE b.ticker=rival_kalshi_forward.ticker
                     )""",
                (market.ticker, asset, series),
            ).fetchone()
        if row is None or row["market_rules_sha256"] != hashlib.sha256(
            market.rules.encode()
        ).hexdigest():
            return None
        if row["close_at"] != _iso(market.close_time):
            return None
        candidate = row["candidate_yes"]
        labels = row["candidate_training_labels"]
        digest = row["candidate_weights_sha256"]
        if candidate is not None and (
            not math.isfinite(candidate) or not 0 < candidate < 1
            or labels is None or int(labels) < MIN_TRAINED
            or not isinstance(digest, str) or len(digest) != 64
        ):
            raise ValueError("Invalid frozen Kalshi model prediction")
        return {
            "ticker": market.ticker,
            "series_ticker": series,
            "issued_at": row["issued_at"],
            "baseline_yes": float(row["baseline_yes"]),
            "candidate_yes": float(candidate) if candidate is not None else None,
            "candidate_training_labels": int(labels) if labels is not None else 0,
            "model": MODEL,
            "approved_model": False,
            "verified_after_cost": False,
            "execution_evidence": self.executable_quote_evidence(
                ticker=market.ticker, quantity=10),
        }

    def summary(self, *, asset: str) -> dict:
        if asset not in ("BTC", "ETH", "SOL", "XRP"):
            raise ValueError("unrecognized Kalshi asset")
        self.initialize()
        with self.store.connect() as conn:
            counts = conn.execute(
                """SELECT COUNT(*) AS observed,
                          SUM(CASE WHEN result IS NOT NULL THEN 1 ELSE 0 END) AS settled
                   FROM rival_kalshi_forward WHERE asset=?""", (asset,),
            ).fetchone()
            rows = conn.execute(
                """SELECT f.ticker,f.series_ticker,f.candidate_yes,f.baseline_yes,
                          f.result,f.issued_at,f.settlement_at
                   FROM rival_kalshi_forward f
                   JOIN rival_kalshi_book_evidence b ON b.ticker=f.ticker
                   WHERE f.asset=? AND f.result IS NOT NULL
                     AND f.candidate_yes IS NOT NULL AND f.settlement_at>f.issued_at
                   ORDER BY f.issued_at""", (asset,),
            ).fetchall()
            verified_rows = conn.execute(
                """SELECT COUNT(*) AS total FROM rival_kalshi_book_evidence b
                   JOIN rival_kalshi_forward f ON f.ticker=b.ticker
                   WHERE f.asset=?""", (asset,),
            ).fetchone()
            legacy = conn.execute(
                """SELECT series_ticker,COUNT(*) AS total
                   FROM rival_kalshi_forward f WHERE asset=?
                   AND result IS NOT NULL AND NOT EXISTS (
                       SELECT 1 FROM rival_kalshi_book_evidence b
                       WHERE b.ticker=f.ticker
                   ) GROUP BY series_ticker""", (asset,),
            ).fetchall()
            states = conn.execute(
                "SELECT updates FROM rival_kalshi_shadow_weights WHERE asset=?",
                (asset,),
            ).fetchall()
        # NEVER pool heterogeneous Kalshi series into a promotion vote.
        # BTC 5m, BTC 15m, and BTC price-above-$X are different target/rule
        # families even when their exact tickers share an underlying coin.
        legacy_by_series = {
            row["series_ticker"]: int(row["total"]) for row in legacy
        }
        by_series = {}
        combined = []
        for row in rows:
            example = {
                "contract_id": row["ticker"], "issued_at": row["issued_at"],
                "settlement_at": row["settlement_at"],
                "prediction": row["candidate_yes"],
                "baseline": row["baseline_yes"],
                "outcome": int(row["result"] == "yes"),
            }
            combined.append(example)
            by_series.setdefault(row["series_ticker"], []).append(example)
        score = binary_outcome_evidence(combined)
        per_series = {}
        for series, examples in sorted(by_series.items()):
            evidence = binary_outcome_evidence(examples)
            eligible = bool(
                evidence["count"] >= MIN_PROSPECTIVE
                and evidence["days"] >= MIN_DAYS
                and evidence["brier_gain"] is not None
                and evidence["brier_gain"] > MIN_BRIER_GAIN
                and evidence["model_ece"] <= .10
                and evidence["daily_brier_gain_lower_bound"] is not None
                and evidence["daily_brier_gain_lower_bound"] > 0
                and evidence["positive_day_share"] >= .60
                # Prior summary-quote labels may have trained legacy weights.
                # No model from a contaminated series is eligible to promote.
                and legacy_by_series.get(series, 0) == 0
            )
            per_series[series] = {
                **evidence, "research_gate_passed": eligible,
                "legacy_unverified_settlements": legacy_by_series.get(series, 0),
                "approved_model": False, "verified_after_cost": False,
            }
        evidence_qualified = any(
            data["research_gate_passed"] for data in per_series.values()
        )
        return {
            "provider": "kalshi", "model": MODEL, "asset": asset,
            "observed": int(counts["observed"]),
            "book_verified_observed": int(verified_rows["total"]),
            "legacy_unverified_settlements": sum(legacy_by_series.values()),
            "settled": int(counts["settled"] or 0),
            "trained_labels": sum(int(state["updates"]) for state in states),
            "candidate_forward_resolved": score["count"],
            "candidate_forward_days": score["days"],
            "candidate_brier": score["model_brier"],
            "kalshi_quote_baseline_brier": score["market_brier"],
            "candidate_log_loss": score["model_log_loss"],
            "market_baseline_log_loss": score["market_log_loss"],
            "candidate_calibration_error": score["model_ece"],
            "market_baseline_calibration_error": score["market_ece"],
            "candidate_daily_gain_lower_bound": score["daily_brier_gain_lower_bound"],
            "by_series": per_series,
            "candidate_research_evidence_qualified": evidence_qualified,
            "approved_model": False, "verified_betting_advantage": False,
        }
