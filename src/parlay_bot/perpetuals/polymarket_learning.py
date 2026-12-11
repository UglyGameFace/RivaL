"""Book-only Polymarket learning from exact terminal payout receipts.

Exchange candles, AI confidence and retrospective oracle guesses never become
labels. Research scores are uncalibrated until measured on frozen live forecasts.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.learning import _sigmoid
from parlay_bot.perpetuals.model_checkpoints import canonical

_LOG = logging.getLogger(__name__)

MODEL = "polymarket-terminal-book-logistic-v1"
MIN_LABELS = 100
# Rows per fetchmany chunk when streaming scorecard reads (the #727
# pattern): the 7-day forward-table reads aggregate incrementally in the
# query's own row order, so outputs are byte-identical to the fetchall
# versions while the peak materialization drops to one chunk.
SCORECARD_FETCH_CHUNK = 2000
# Provisional near-even research filter, not a calibrated profit or confidence gate.
MIN_DIRECTIONAL_MARGIN = 0.05


def book_features(notice):
    up, down = notice.up_ask, notice.down_ask
    fraction = (notice.expires-notice.quote_at).total_seconds()/(notice.horizon*60)
    depth_up = notice.up_average_ask if notice.up_average_ask is not None else up
    depth_down = notice.down_average_ask if notice.down_average_ask is not None else down
    values = (up, down, up/(up+down), up+down-1,
              depth_up-up, depth_down-down, max(0., min(1., fraction)),
              float(notice.price_to_beat is not None), up-down, depth_up-depth_down)
    if any(not math.isfinite(v) or abs(v) > 5 for v in values):
        raise ValueError("invalid contract book features")
    return values


START_PRICE_WINDOW = timedelta(seconds=90)
# Before this time the market price was taken when the forecast was issued,
# which could be minutes into the contract; such rows count only if issued
# within START_PRICE_WINDOW of the start.
START_PRICE_FROZEN_FROM = datetime(2026, 11, 4, 3, 15, tzinfo=UTC)
# Published crypto schedule as of 2026-11-06. New contest receipts require
# the exact market's feeSchedule; this default serves legacy research only.
POLYMARKET_CRYPTO_FEE_RATE = 0.07


def polymarket_fee(price: float, rate: float = POLYMARKET_CRYPTO_FEE_RATE) -> float:
    """USDC per taker share, before order-level five-decimal rounding."""
    if not all(math.isfinite(x) for x in (price, rate)) or not 0 <= price <= 1 or rate < 0:
        raise ValueError("invalid fee inputs")
    return rate * price * (1 - price)


_FORWARD_FEE_COLUMNS = ("fee_rate", "up_average_ask", "down_average_ask")


def _ensure_forward_fee_columns(conn, store) -> None:
    """Idempotently add per-contract fee evidence to forward rows.

    CREATE TABLE IF NOT EXISTS cannot extend a table created before this
    change, so extend it after the shared DDL runs -- introspect first, the
    same additive pattern as convergence_quotes' reference_level repair.
    The columns stay nullable: rows issued before the change keep unknown
    fee evidence instead of a fabricated one, and after-fee readers fall
    back to the published schedule for them.
    """
    present = set(store.database.column_names(
        conn, "rival_polymarket_model_forward"))
    for name in _FORWARD_FEE_COLUMNS:
        if name not in present:
            conn.execute(
                "ALTER TABLE rival_polymarket_model_forward"
                f" ADD COLUMN {name} DOUBLE PRECISION"
            )
            present.add(name)


# Polymarket's published crypto fee schedule changed at this instant:
# before it, every crypto Up/Down market used the 0.07 coefficient; from
# it, BTC 5m/15m use 0.05 and all other crypto Up/Down markets use 0.01.
# Recorded production fee evidence agrees for the pre-change period:
# every Polymarket snapshot taken by the convergence collector before
# the change carries fee_rate 0.07 (10,460 of 10,460 checked 2026-11-20).
FEE_SCHEDULE_CHANGE_AT = datetime(2026, 11, 20, 23, 59, tzinfo=UTC)


def polymarket_scheduled_fee_rate(*, asset, horizon, issued_at) -> float:
    """The venue's published taker-fee coefficient for a crypto contract."""
    if issued_at < FEE_SCHEDULE_CHANGE_AT:
        return POLYMARKET_CRYPTO_FEE_RATE
    if asset == "BTC" and horizon in (5, 15):
        return 0.05
    return 0.01


# --- Mid-window checkpoint recording (EVT tail test data path) -----------
# The observations table holds exactly ONE book snapshot per contract --
# the first notice, which lands a median of ~41 s after window open. The
# EVT tail feasibility probe (2026-12-11) measured that no cheap tail side
# exists that early, so a tail test can only ever be designed against a
# LATER checkpoint. This records, for BTC 60-minute contracts only, the
# first notice at or after CHECKPOINT_SECONDS into the window into a
# sibling table with the same shape as rival_polymarket_observations,
# plus the checkpoint identity and the market's own fee evidence, so a
# grader can select either checkpoint and read fees from recorded
# evidence (the threshold_markets pattern) instead of a constant.
CHECKPOINT_ASSET = "BTC"
CHECKPOINT_HORIZON = 60
CHECKPOINT_SECONDS = 1800
# The research loop's cadence is ~90 s, so the first post-target notice
# normally lands within a couple of minutes of the target. The tolerance
# bounds how late a notice may be and still count as the +1800 s
# checkpoint; the row stores the ACTUAL offset, so a grader may tighten.
CHECKPOINT_TOLERANCE_SECONDS = 600


def checkpoint_offset_seconds(notice) -> float:
    """Seconds from window open to the notice's source quote time."""
    return (notice.quote_at - notice.issued).total_seconds()


def checkpoint_status(notice) -> str:
    """Classify a notice against the checkpoint rule, without any I/O.

    One of: out_of_scope, not_due, window_passed, due.
    """
    if notice.asset != CHECKPOINT_ASSET or int(notice.horizon) != CHECKPOINT_HORIZON:
        return "out_of_scope"
    offset = checkpoint_offset_seconds(notice)
    if offset < CHECKPOINT_SECONDS:
        return "not_due"
    if offset >= CHECKPOINT_SECONDS + CHECKPOINT_TOLERANCE_SECONDS:
        return "window_passed"
    return "due"


def _checkpoint_fee_evidence(notice):
    """(fee_rate, fee_schedule_json, fee_evidence_json) or None.

    Fail-closed: the notice must carry the market's own fee evidence --
    a parsed fee_rate AND the reader's fee-evidence receipt stating the
    market's feeSchedule. A positively fee-free market (feesEnabled
    false, rate 0.0) is complete evidence with no schedule; anything
    else missing stays unrecorded rather than silently fee-less.
    """
    rate = getattr(notice, "fee_rate", None)
    evidence = getattr(notice, "fee_evidence", None)
    if rate is None or not isinstance(evidence, dict):
        return None
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(rate) or not 0 <= rate <= 1:
        return None
    schedule = evidence.get("fee_schedule")
    if schedule is None and evidence.get("fees_enabled") is not False:
        return None
    if not evidence.get("receipt_sha256"):
        return None
    try:
        schedule_json = canonical(schedule) if schedule is not None else None
        evidence_json = canonical(evidence)
    except (TypeError, ValueError):
        return None
    return rate, schedule_json, evidence_json


def after_fee_call_net(*, probability_up, direction, features, market_baseline,
                       asset, horizon, issued_at):
    """Net per 1-share unit for one settled call, or None when unpriceable.

    The model takes the side its probability favoured at the recorded
    depth-average ask of its issuance book (features[0]/[1] are the best
    asks, features[4]/[5] the depth-average offsets, as recorded by
    book_features). The stored observation is only trusted as the
    issuance book when its implied baseline equals the forward row's
    frozen market_baseline; anything else is excluded rather than priced
    from the wrong book. Payout is 1 when the favoured side won, else 0,
    minus the taker fee at the published schedule rate for the contract.
    """
    try:
        values = [float(v) for v in features]
        if len(values) < 6:
            return None
        up_ask, down_ask = values[0], values[1]
        if not (math.isfinite(up_ask) and math.isfinite(down_ask)) \
                or up_ask + down_ask <= 0:
            return None
        if abs(up_ask / (up_ask + down_ask) - float(market_baseline)) > 1e-9:
            return None
        probability = float(probability_up)
        if probability == .5:
            return None
        up = probability > .5
        price = (up_ask + values[4]) if up else (down_ask + values[5])
    except (TypeError, ValueError, IndexError):
        return None
    if not math.isfinite(price) or not 0 < price < 1:
        return None
    rate = polymarket_scheduled_fee_rate(
        asset=asset, horizon=horizon, issued_at=issued_at)
    won = (direction == "UP") == up
    return (1.0 if won else 0.0) - price - polymarket_fee(price, rate)


class PolymarketOutcomeLearner:
    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._initialized = False
        # Optional: RivaL's pooled multi-year model (set by the bot). Its one
        # forecast per contract is stored beside this book model's forecast.
        self.pooled_forecaster = None
        self._pooled_done: dict[str, float] = {}
        # Market's implied P(up) frozen at its first look within START_PRICE_WINDOW
        # of the contract start: the fair price to compare a start-time forecast to.
        self._start_price: dict[str, tuple[float, float]] = {}

    def initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            with self.store.connect() as conn:
                conn.executescript("""CREATE TABLE IF NOT EXISTS rival_polymarket_observations (
                    slug TEXT PRIMARY KEY,condition_id TEXT NOT NULL,asset TEXT NOT NULL,
                    horizon INTEGER NOT NULL,resolution_source TEXT NOT NULL,
                    expires_at TEXT NOT NULL,observed_at TEXT NOT NULL,
                    features_json TEXT NOT NULL,evidence_sha256 TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    learned_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_rival_poly_observed_expiry
                    ON rival_polymarket_observations(expires_at);
                CREATE INDEX IF NOT EXISTS idx_rival_poly_observations_expiry_cover
                    ON rival_polymarket_observations(expires_at,slug,condition_id);
                CREATE INDEX IF NOT EXISTS idx_rival_poly_learning_scope
                    ON rival_polymarket_observations(asset,horizon,resolution_source,learned_at);
                CREATE TABLE IF NOT EXISTS rival_polymarket_model_state (
                    asset TEXT NOT NULL,horizon INTEGER NOT NULL,resolution_source TEXT NOT NULL,
                    model_version TEXT NOT NULL,weights_json TEXT NOT NULL,weights_sha256 TEXT NOT NULL,
                    updates INTEGER NOT NULL,trained_at TEXT NOT NULL,
                    PRIMARY KEY(asset,horizon,resolution_source,model_version)
                );
                CREATE TABLE IF NOT EXISTS rival_polymarket_model_forward (
                    slug TEXT NOT NULL,model_version TEXT NOT NULL,issued_at TEXT NOT NULL,
                    weights_sha256 TEXT NOT NULL,probability_up DOUBLE PRECISION NOT NULL,market_baseline DOUBLE PRECISION NOT NULL,
                    fee_rate DOUBLE PRECISION,up_average_ask DOUBLE PRECISION,down_average_ask DOUBLE PRECISION,
                    PRIMARY KEY(slug,model_version)
                );
                CREATE TABLE IF NOT EXISTS rival_polymarket_pooled_quotes (
                    slug TEXT PRIMARY KEY, up_ask DOUBLE PRECISION NOT NULL,
                    down_ask DOUBLE PRECISION NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rival_polymarket_checkpoints (
                    slug TEXT NOT NULL,checkpoint_seconds INTEGER NOT NULL,
                    offset_seconds DOUBLE PRECISION NOT NULL,
                    condition_id TEXT NOT NULL,asset TEXT NOT NULL,
                    horizon INTEGER NOT NULL,resolution_source TEXT NOT NULL,
                    expires_at TEXT NOT NULL,observed_at TEXT NOT NULL,
                    features_json TEXT NOT NULL,evidence_sha256 TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    fee_rate DOUBLE PRECISION NOT NULL,fee_schedule_json TEXT,
                    fee_evidence_json TEXT NOT NULL,
                    PRIMARY KEY(slug,checkpoint_seconds)
                );
                CREATE INDEX IF NOT EXISTS idx_rival_poly_checkpoints_scope
                    ON rival_polymarket_checkpoints(asset,horizon,checkpoint_seconds,observed_at);""")
                _ensure_forward_fee_columns(conn, self.store)
            self._initialized = True

    def contest_forecasts(self, notice) -> dict:
        """Fresh algorithm forecasts on ONE checkpoint book, never older calls.

        Read existing learned state without training or rewriting any forward
        call. The online logistic algorithm is fixed; pooled artifacts have
        separate immutable identities and must enroll before their test batch.
        """
        self.initialize()
        result = {}
        with self._lock, self.store.connect() as conn:
            state = conn.execute(
                "SELECT * FROM rival_polymarket_model_state WHERE asset=? AND horizon=? "
                "AND resolution_source=? AND model_version=?",
                (notice.asset, notice.horizon, notice.resolution_source, MODEL),
            ).fetchone()
        if state is not None and int(state["updates"]) >= MIN_LABELS:
            weights = json.loads(state["weights_json"])
            if (len(weights) == 11 and all(math.isfinite(w) for w in weights)
                    and hashlib.sha256(canonical(weights).encode()).hexdigest() == state["weights_sha256"]):
                p = _sigmoid(sum(w*x for w, x in zip(weights, (1., *book_features(notice)))))
                result[MODEL] = (p, state["weights_sha256"])
        if self.pooled_forecaster is not None:
            try:
                result.update(self.pooled_forecaster.contest_forecasts(
                    asset=notice.asset, horizon=notice.horizon, opens_at=notice.issued))
            except Exception:
                import logging
                logging.getLogger(__name__).warning("Pooled contest candidate unavailable", exc_info=True)
        return result

    def _issue_pooled(self, notice, now):
        """One pooled-model forecast per contract, from data up to its start."""
        if self.pooled_forecaster is None or notice.slug in self._pooled_done:
            return
        if (notice.slug not in self._start_price
                and notice.quote_at - notice.issued <= START_PRICE_WINDOW):
            self._start_price[notice.slug] = (notice.up_ask, notice.down_ask)
        if notice.slug not in self._start_price:
            # First seen too late: the market already knew more than the
            # model's start-time inputs. Never compared, never scored.
            self._pooled_done[notice.slug] = now.timestamp()
            return
        if len(self._start_price) > 5000:
            self._start_price = {k: v for k, v in self._start_price.items()
                                 if k not in self._pooled_done}
        if len(self._pooled_done) > 5000:
            cutoff = now.timestamp() - 86400
            self._pooled_done = {k: v for k, v in self._pooled_done.items() if v > cutoff}
        try:
            result = self.pooled_forecaster.forecast(
                asset=notice.asset, horizon=notice.horizon, opens_at=notice.issued, now=now,
            )
            if result is None:
                return  # e.g. the bar at the start is not collected yet: retry
            self._pooled_done[notice.slug] = now.timestamp()
            up_ask, down_ask = self._start_price.pop(notice.slug)
            market = up_ask / (up_ask + down_ask)
            with self.store.connect() as conn:
                conn.execute(
                    "INSERT INTO rival_polymarket_model_forward "
                    "(slug,model_version,issued_at,weights_sha256,probability_up,market_baseline) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (notice.slug, "pooled:" + result["family"], datetime.now(UTC).isoformat(),
                     result["model_sha256"],
                     float(result["probability"]), market),
                )
                conn.execute(
                    "INSERT INTO rival_polymarket_pooled_quotes (slug,up_ask,down_ask) "
                    "VALUES (?,?,?) ON CONFLICT DO NOTHING", (notice.slug, up_ask, down_ask))
        except Exception:  # the book model must never depend on the pooled model
            import logging
            logging.getLogger(__name__).warning("Pooled Polymarket forecast unavailable",
                                                exc_info=True)

    def observe_checkpoint(self, notice, *, now: datetime | None = None) -> str:
        """Record the BTC 60m +1800s checkpoint snapshot for one notice.

        Returns a fixed status string: out_of_scope, not_due,
        window_passed, missing_fee_evidence, invalid_book, recorded, or
        already_recorded. Idempotent: the (slug, checkpoint) primary key
        plus DO NOTHING keeps the FIRST qualifying notice; retries and
        restarts never duplicate or overwrite it. Fail-closed: a notice
        without the market's own fee evidence, or with an unusable book,
        records nothing.
        """
        status = checkpoint_status(notice)
        if status != "due":
            return status
        fee = _checkpoint_fee_evidence(notice)
        if fee is None:
            return "missing_fee_evidence"
        fee_rate, schedule_json, fee_evidence_json = fee
        try:
            features = book_features(notice)
        except ValueError:
            return "invalid_book"
        self.initialize()
        observed = now or datetime.now(UTC)
        offset = checkpoint_offset_seconds(notice)
        encoded = canonical(features)
        raw_evidence = canonical({
            "slug": notice.slug, "condition_id": notice.condition_id,
            "up_token_id": notice.up_token_id, "down_token_id": notice.down_token_id,
            "source_quote_at": notice.quote_at.isoformat(),
            "resolution_source": notice.resolution_source, "rules": notice.rules,
            "opens_at": notice.issued.isoformat(), "expires_at": notice.expires.isoformat(),
            "features": features, "checkpoint_seconds": CHECKPOINT_SECONDS,
            "offset_seconds": offset, "fee_rate": fee_rate,
        })
        evidence = hashlib.sha256(raw_evidence.encode()).hexdigest()
        with self._lock, self.store.connect() as conn:
            result = conn.execute(
                "INSERT INTO rival_polymarket_checkpoints "
                "(slug,checkpoint_seconds,offset_seconds,condition_id,asset,horizon,"
                "resolution_source,expires_at,observed_at,features_json,evidence_sha256,"
                "evidence_json,fee_rate,fee_schedule_json,fee_evidence_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (notice.slug, CHECKPOINT_SECONDS, offset, notice.condition_id,
                 notice.asset, notice.horizon, notice.resolution_source,
                 notice.expires.isoformat(), observed.isoformat(), encoded, evidence,
                 raw_evidence, fee_rate, schedule_json, fee_evidence_json),
            )
        return "recorded" if result.rowcount == 1 else "already_recorded"

    def observe(self, notice):
        """Persist one original observation, update state, issue fresh research.

        Every live quote can be scored. Only the first pre-resolution forecast
        per contract counts as forward evidence, regardless of quote frequency.
        """
        self.initialize()
        now = datetime.now(UTC)
        if not (notice.issued <= notice.quote_at <= now < notice.expires and
                now-notice.quote_at <= timedelta(seconds=25)):
            return None
        try:
            self.observe_checkpoint(notice, now=now)
        except Exception:  # noqa: BLE001 - checkpoint recording never blocks learning
            _LOG.warning("Polymarket checkpoint recording unavailable slug=%s",
                         notice.slug, exc_info=True)
        self._issue_pooled(notice, now)
        features = book_features(notice)
        encoded = canonical(features)
        raw_evidence = canonical({
            "slug": notice.slug, "condition_id": notice.condition_id,
            "up_token_id": notice.up_token_id, "down_token_id": notice.down_token_id,
            "source_quote_at": notice.quote_at.isoformat(),
            "resolution_source": notice.resolution_source, "rules": notice.rules,
            "opens_at": notice.issued.isoformat(), "expires_at": notice.expires.isoformat(),
            "features": features,
        })
        evidence = hashlib.sha256(raw_evidence.encode()).hexdigest()
        scope = (notice.asset, notice.horizon, notice.resolution_source, MODEL)
        with self._lock, self.store.connect() as conn:
            conn.execute(
                "INSERT INTO rival_polymarket_observations "
                "(slug,condition_id,asset,horizon,resolution_source,expires_at,observed_at,features_json,evidence_sha256,evidence_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(slug) DO NOTHING",
                (notice.slug, notice.condition_id, notice.asset, notice.horizon, notice.resolution_source,
                 notice.expires.isoformat(), now.isoformat(), encoded, evidence, raw_evidence),
            )
            zeros = canonical([0.] * 11)
            conn.execute(
                "INSERT INTO rival_polymarket_model_state "
                "(asset,horizon,resolution_source,model_version,weights_json,weights_sha256,updates,trained_at) "
                "VALUES (?,?,?,?,?,?,0,?) ON CONFLICT DO NOTHING",
                (*scope, zeros, hashlib.sha256(zeros.encode()).hexdigest(), now.isoformat()),
            )
            lock = " FOR UPDATE" if self.store.database.backend == "postgres" else ""
            state = conn.execute(
                "SELECT * FROM rival_polymarket_model_state WHERE asset=? AND horizon=? "
                "AND resolution_source=? AND model_version=?"+lock, scope,
            ).fetchone()
            weights = json.loads(state["weights_json"])
            if (len(weights) != 11 or any(not math.isfinite(w) for w in weights)
                or hashlib.sha256(canonical(weights).encode()).hexdigest() != state["weights_sha256"]):
                raise ValueError("corrupt Polymarket learned state")
            rows = conn.execute(
                "SELECT v.slug,v.features_json,o.direction FROM rival_polymarket_observations v "
                "JOIN rival_polymarket_ai_outcomes o ON o.slug=v.slug AND o.condition_id=v.condition_id "
                "WHERE v.asset=? AND v.horizon=? AND v.resolution_source=? AND v.learned_at IS NULL "
                "AND v.observed_at<v.expires_at AND o.resolved_at>=v.expires_at AND o.observed_at<=? "
                "ORDER BY o.observed_at,v.slug LIMIT 200",
                (*scope[:3], now.isoformat()),
            ).fetchall()
            updates = int(state["updates"])
            for row in rows:
                x = (1., *json.loads(row["features_json"]))
                y = int(row["direction"] == "UP")
                error = y-_sigmoid(sum(w*v for w, v in zip(weights, x)))
                for i, value in enumerate(x):
                    weights[i] += .025 * (error*value-(.001*weights[i] if i else 0))
                conn.execute("UPDATE rival_polymarket_observations SET learned_at=? WHERE slug=? AND learned_at IS NULL",
                             (now.isoformat(), row["slug"]))
                updates += 1
            weights_json = canonical(weights)
            weight_sha = hashlib.sha256(weights_json.encode()).hexdigest()
            if rows:
                conn.execute(
                    "UPDATE rival_polymarket_model_state SET weights_json=?,weights_sha256=?,updates=?,trained_at=? "
                    "WHERE asset=? AND horizon=? AND resolution_source=? AND model_version=?",
                    (weights_json, weight_sha, updates, now.isoformat(), *scope),
                )
            if updates < MIN_LABELS:
                return None
            issued = datetime.now(UTC)
            if issued >= notice.expires or issued-notice.quote_at > timedelta(seconds=25):
                return None
            candidate_p = _sigmoid(sum(w*x for w, x in zip(weights, (1., *features))))
            conn.execute(
                "INSERT INTO rival_polymarket_model_forward "
                "(slug,model_version,issued_at,weights_sha256,probability_up,market_baseline,"
                "fee_rate,up_average_ask,down_average_ask) "
                "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (notice.slug, MODEL, issued.isoformat(), weight_sha, candidate_p,
                 notice.up_ask/(notice.up_ask+notice.down_ask),
                 notice.fee_rate, notice.up_average_ask, notice.down_average_ask),
            )
            # Always render the first prospectively issued model forecast.
            # The original forward row and observation are immutable even if
            # book quotes or the continuously learned weights move afterward.
            first = conn.execute(
                "SELECT f.issued_at,f.probability_up,f.weights_sha256,v.evidence_sha256 "
                "FROM rival_polymarket_model_forward f "
                "JOIN rival_polymarket_observations v ON v.slug=f.slug "
                "WHERE f.slug=? AND f.model_version=? AND v.condition_id=?",
                (notice.slug, MODEL, notice.condition_id),
            ).fetchone()
            if first is None:
                return None  # Never reconstruct a call from mismatched evidence.
            p = float(first["probability_up"])
            issued = datetime.fromisoformat(first["issued_at"])
            evidence = str(first["evidence_sha256"])
            weight_sha = str(first["weights_sha256"])
            if not (math.isfinite(p) and 0 <= p <= 1
                    and notice.issued <= issued < notice.expires):
                return None
        direction = ("WAIT" if abs(p - .5) < MIN_DIRECTIONAL_MARGIN
                     else "UP" if p > .5 else "DOWN")
        return {"direction": direction,
                "probability_up": p, "issued_at": issued, "model": MODEL,
                "evidence_sha256": evidence, "training_labels": updates,
                "weights_sha256": weight_sha}

    def pooled_summary(self, *, asset, horizon, days=7, edge=0.05):
        """The pooled model vs the market's own price, on resolved contracts.

        'value' bets: contracts where the model's UP probability differs from
        the market's by at least `edge`; the model's side is 'bought' at the
        market's implied price (before spread and fees) and paid 1 if right.
        """
        self.initialize()
        clock = datetime.now(UTC)
        since = (clock - timedelta(days=days)).isoformat()

        def fair(row) -> bool:
            issued = datetime.fromisoformat(str(row["issued_at"]))
            start = (datetime.fromisoformat(str(row["expires_at"]))
                     - timedelta(minutes=int(row["horizon"])))
            return issued >= START_PRICE_FROZEN_FROM or issued - start <= START_PRICE_WINDOW

        # Streamed in SCORECARD_FETCH_CHUNK chunks with incremental
        # aggregation in the query's own row order: every sum below adds
        # the same terms in the same order the fetchall version's list
        # comprehensions did, so the returned dict is byte-identical.
        n = 0
        model_brier = market_brier = 0.0
        accuracy = 0
        bets_sum = 0.0
        bets_count = bets_wins = 0
        priced = 0
        stakes = profit = 0.0
        real_bets = real_wins = 0
        with self.store.connect() as conn:
            cursor = conn.execute(
                "SELECT f.probability_up,f.market_baseline,o.direction,"
                "f.issued_at,v.expires_at,v.horizon,q.up_ask,q.down_ask "
                "FROM rival_polymarket_model_forward f "
                "LEFT JOIN rival_polymarket_pooled_quotes q ON q.slug=f.slug "
                "JOIN rival_polymarket_observations v ON v.slug=f.slug "
                "JOIN rival_polymarket_ai_outcomes o "
                "ON o.slug=f.slug AND o.condition_id=v.condition_id "
                "WHERE f.model_version LIKE 'pooled:%' AND f.issued_at>=? AND f.issued_at<=? "
                "AND f.issued_at<v.expires_at AND o.direction IN ('UP','DOWN') "
                "AND f.probability_up BETWEEN 0 AND 1 AND f.market_baseline BETWEEN 0 AND 1 "
                "AND v.asset=? AND v.horizon=?",
                (since, clock.isoformat(), asset, horizon),
            )
            while True:
                chunk = cursor.fetchmany(SCORECARD_FETCH_CHUNK)
                if not chunk:
                    break
                for row in chunk:
                    if not fair(row):
                        continue
                    n += 1
                    y = int(row["direction"] == "UP")
                    p = float(row["probability_up"])
                    m = float(row["market_baseline"])
                    model_brier += (p - y) ** 2
                    market_brier += (m - y) ** 2
                    accuracy += (p > .5) == (y == 1)
                    if p - m >= edge:
                        bet = y - m          # bought UP at m
                        bets_sum += bet
                        bets_count += 1
                        bets_wins += bet > 0
                    elif m - p >= edge:
                        bet = (1 - y) - (1 - m)  # bought DOWN at 1-m
                        bets_sum += bet
                        bets_count += 1
                        bets_wins += bet > 0
                    # Real start-time asks plus Polymarket's crypto taker
                    # fee, where recorded. The fee coefficient is the
                    # venue's published schedule for the contract's own
                    # series and issue time (0.07 before the 2026-11-20
                    # 23:59 UTC change, 0.05 for BTC 5m/15m and 0.01 for
                    # all other crypto after it) — never the flat legacy
                    # default.
                    if row["up_ask"] is not None and row["down_ask"] is not None:
                        priced += 1
                        rate = polymarket_scheduled_fee_rate(
                            asset=asset, horizon=horizon,
                            issued_at=datetime.fromisoformat(str(row["issued_at"])))
                        for side_p, ask, win in (
                                (p, float(row["up_ask"]), y == 1),
                                (1 - p, float(row["down_ask"]), y == 0)):
                            cost = ask + polymarket_fee(ask, rate)
                            if 0 < ask < 1 and side_p - cost >= edge:
                                real_bets += 1
                                real_wins += win
                                stakes += cost
                                profit += (1.0 if win else 0.0) - cost
        if not n:
            return {"contracts": 0, "score_window_days": days}
        return {
            "contracts": n, "score_window_days": days,
            "model_brier": model_brier / n,
            "market_brier": market_brier / n,
            "model_accuracy": accuracy / n,
            "value_bets": bets_count,
            "value_bet_wins": bets_wins,
            "value_bet_avg_return": bets_sum / bets_count if bets_count else None,
            "priced_contracts": priced,
            "real_value_bets": real_bets, "real_value_bet_wins": real_wins,
            "real_return_per_dollar_after_fees": profit / stakes if stakes else None,
        }

    def summary(self, *, asset=None, horizon=None):
        """Recent *issued* model calls; lifetime training is a separate count.

        A contract resolved this week is not a seven-day prediction if the
        forecast was issued months ago. Invalid or incomplete receipts must
        never be counted as correct predictions or zero Brier error.
        """
        self.initialize()
        clock = datetime.now(UTC)
        since = (clock - timedelta(days=7)).isoformat()
        where, params = (
            (" WHERE asset=? AND horizon=?", (asset, horizon))
            if asset is not None else ("", ())
        )
        # Streamed in SCORECARD_FETCH_CHUNK chunks with incremental
        # aggregation in the query's own row order (the #727 pattern):
        # every sum adds the same terms in the same order the fetchall
        # version's loops did, so the returned dict is byte-identical.
        count = 0
        forward_brier = market_brier = 0.0
        nets_sum = 0.0
        nets_count = 0
        with self.store.connect() as conn:
            counts = conn.execute(
                "SELECT COUNT(*) AS observed, "
                "SUM(CASE WHEN learned_at IS NOT NULL THEN 1 ELSE 0 END) AS learned "
                "FROM rival_polymarket_observations" + where, params,
            ).fetchone()
            cursor = conn.execute(
                "SELECT f.probability_up,f.market_baseline,o.direction,"
                "f.issued_at,v.asset,v.horizon,v.features_json "
                "FROM rival_polymarket_model_forward f "
                "JOIN rival_polymarket_observations v ON v.slug=f.slug "
                "JOIN rival_polymarket_ai_outcomes o "
                "ON o.slug=f.slug AND o.condition_id=v.condition_id "
                "WHERE f.model_version=? AND f.issued_at>=? AND f.issued_at<=? "
                "AND f.issued_at<v.expires_at AND f.issued_at<o.resolved_at "
                "AND o.resolved_at>=v.expires_at "
                "AND o.observed_at>=v.expires_at AND o.observed_at<=? "
                "AND o.direction IN ('UP','DOWN') "
                "AND f.probability_up BETWEEN 0 AND 1 "
                "AND f.market_baseline BETWEEN 0 AND 1 "
                + ("AND v.asset=? AND v.horizon=?" if asset is not None else ""),
                (MODEL, since, clock.isoformat(), clock.isoformat(), *params),
            )
            while True:
                chunk = cursor.fetchmany(SCORECARD_FETCH_CHUNK)
                if not chunk:
                    break
                for r in chunk:
                    count += 1
                    forward_brier += (
                        r["probability_up"] - int(r["direction"] == "UP")) ** 2
                    market_brier += (
                        r["market_baseline"] - int(r["direction"] == "UP")) ** 2
                    try:
                        issued = datetime.fromisoformat(str(r["issued_at"]))
                        features = json.loads(r["features_json"])
                    except (TypeError, ValueError):
                        continue
                    if issued.tzinfo is None:
                        continue
                    net = after_fee_call_net(
                        probability_up=r["probability_up"], direction=r["direction"],
                        features=features, market_baseline=r["market_baseline"],
                        asset=r["asset"], horizon=int(r["horizon"]), issued_at=issued)
                    if net is not None:
                        nets_sum += net
                        nets_count += 1
        return {
            "observed_contracts": int(counts["observed"]),
            "learned_contracts": int(counts["learned"] or 0),
            "settled_forward_contracts": count,
            "after_fee_calls": nets_count,
            "after_fee_mean_net_cents": (
                nets_sum / nets_count * 100 if nets_count else None),
            "score_window_days": 7,
            "model": MODEL,
            "forward_brier": (
                forward_brier / count if count else None
            ),
            "market_baseline_brier": (
                market_brier / count if count else None
            ),
            "verified_trading_edge": False,
        }
