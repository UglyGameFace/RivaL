"""Self-learning challenger for the stock lane (shadow only).

Owner directive (2026-12-01): the improvement path for the stock
lane is a model that updates ITSELF from its own graded results,
fed the correct data -- not human patching. This module is that
learner. It is a challenger, never the serving model:

- It issues SHADOW calls only, into its own tables, alongside the
  baseline (``stock-baseline-v1``) at the same 10:00 / 13:00 ET
  windows. It changes no live behavior, no panel, no gate.
- It learns by online logistic regression (SGD on log-loss) from
  the venue-published grades the baseline settler already wrote
  (``rival_stock_grades``), per scope: one model per
  venue x underlying, plus one pooled model per venue. The market
  price at issuance is a feature, so the learner must learn WHEN
  to agree or disagree with traders, not just a direction.
- Shrinkage: a scope's issued probability blends its raw model
  output with the market price by graded-sample count
  (``alpha = n / (n + 25)``), so with few samples it stays close
  to the market instead of inventing confidence.
- Guards: updates are skipped for rows whose baseline reference
  was the session-first-stamp fallback, rows with incomplete
  features, and non-decisive (50-50) outcomes. Every update is
  audit-logged with before/after weights.
- Kill switch: if a venue's pooled shadow Brier over its last 30
  graded calls is worse than the market's by more than 0.10, the
  learner disables itself (state flag + log). It never touches
  anything else.

Judged under the existing evaluation-only stock gate against both
the baseline and the market price; nothing here promotes anything.
Calls-only: no order is ever placed from this module.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from datetime import UTC, date, datetime

from parlay_bot.perpetuals.stock_calls import SINGLE_NAMES
from parlay_bot.perpetuals.stock_thresholds import ET

_LOG = logging.getLogger(__name__)

MODEL = "stock-learner-v1"
UPDATES_RETENTION_DAYS = 180
KILL_MIN_GRADED = 30
KILL_BRIER_GAP = 0.10
BLEND_PRIOR = 25.0

FEATURE_NAMES: tuple[str, ...] = (
    "bias", "logit_market", "baseline_minus_market", "z_distance",
    "intraday_return", "intraday_range", "overnight_gap",
    "vix_change", "relative_strength", "spread", "sigma_daily",
    "hours_frac", "dow_frac", "vol_ratio", "earnings_proximity",
    "iv_premium",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_stock_learner_calls (
    call_id INTEGER PRIMARY KEY,
    baseline_call_id INTEGER NOT NULL UNIQUE,
    market_key INTEGER NOT NULL,
    venue TEXT NOT NULL, underlying TEXT NOT NULL, family TEXT NOT NULL,
    issued_at TEXT NOT NULL, issued_window TEXT NOT NULL,
    direction TEXT NOT NULL,
    probability_yes DOUBLE PRECISION NOT NULL,
    raw_probability_yes DOUBLE PRECISION NOT NULL,
    market_yes_at_issue DOUBLE PRECISION NOT NULL,
    baseline_probability_yes DOUBLE PRECISION,
    features_json TEXT, features_sha256 TEXT,
    outcome_value DOUBLE PRECISION, graded_at TEXT,
    brier_learner DOUBLE PRECISION, brier_market DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_stock_learner_calls_market
    ON rival_stock_learner_calls (market_key);
CREATE TABLE IF NOT EXISTS rival_stock_learner_state (
    scope TEXT PRIMARY KEY,
    weights_json TEXT NOT NULL,
    n_updates INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rival_stock_learner_updates (
    update_id INTEGER PRIMARY KEY,
    at TEXT NOT NULL, scope TEXT NOT NULL,
    learner_call_id INTEGER NOT NULL,
    outcome_value DOUBLE PRECISION NOT NULL,
    learning_rate DOUBLE PRECISION NOT NULL,
    weights_before TEXT NOT NULL, weights_after TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stock_learner_updates_at
    ON rival_stock_learner_updates (at);
CREATE TABLE IF NOT EXISTS rival_stock_daily_bars (
    underlying TEXT NOT NULL, day TEXT NOT NULL,
    close DOUBLE PRECISION NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (underlying, day)
);
CREATE TABLE IF NOT EXISTS rival_stock_earnings_dates (
    underlying TEXT NOT NULL, earnings_date TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (underlying, earnings_date)
);
CREATE TABLE IF NOT EXISTS rival_stock_iv_snapshots (
    underlying TEXT NOT NULL, day TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    iv30 DOUBLE PRECISION NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (underlying, day)
);
"""

# Cboe delayed-quotes symbol per call underlying (probe 2026-12-01:
# cdn-api.cboe.com direct host + Referer header, keyless, ~520 B).
CBOE_IV_SYMBOL: dict[str, str] = {
    "SPX": "_SPX", "NDX": "_NDX", "NVDA": "NVDA", "AAPL": "AAPL",
    "MSFT": "MSFT", "TSLA": "TSLA", "GOOGL": "GOOGL", "AMZN": "AMZN",
    "META": "META",
}
CBOE_QUOTES_BASE = "https://cdn-api.cboe.com/api/global/delayed_quotes/quotes"

_CALL_COLUMNS = (
    "baseline_call_id", "market_key", "venue", "underlying", "family",
    "issued_at", "issued_window", "direction", "probability_yes",
    "raw_probability_yes", "market_yes_at_issue",
    "baseline_probability_yes", "features_json", "features_sha256",
)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _clip(value: float, lo: float = -4.0, hi: float = 4.0) -> float:
    return min(hi, max(lo, value))


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    exp_v = math.exp(value)
    return exp_v / (1.0 + exp_v)


def _logit(prob: float) -> float:
    prob = min(0.99, max(0.01, prob))
    return math.log(prob / (1.0 - prob))


def initial_weights() -> list[float]:
    """The market-only prior: raw output == market price at n=0."""
    weights = [0.0] * len(FEATURE_NAMES)
    weights[FEATURE_NAMES.index("logit_market")] = 1.0
    return weights


def build_features(*, market_yes: float, baseline_yes: float,
                   level: float, strike: float, sigma_daily: float,
                   hours_to_close: float, day: date,
                   intraday_first: float | None,
                   intraday_high: float | None,
                   intraday_low: float | None,
                   prev_day_last: float | None,
                   vix_first: float | None, vix_now: float | None,
                   benchmark_intraday_return: float | None,
                   yes_bid: float | None, yes_ask: float | None,
                   is_single_name: bool,
                   vol_ratio: float | None = None,
                   earnings_days: float | None = None,
                   iv_premium: float | None = None) -> dict | None:
    """Feature dict from stored data; None when a core input is absent.

    Core inputs (market price, baseline probability, level, strike,
    vol) must exist -- a call is never issued on invented features.
    Path inputs (intraday/overnight/VIX/benchmark) degrade to 0.0
    with their presence recorded, because a missing morning stamp
    must not silently fabricate a signal either way.
    """
    if level <= 0 or strike <= 0 or sigma_daily <= 0:
        return None
    sigma_t = sigma_daily * math.sqrt(max(hours_to_close, 0.0) / 6.5)
    if sigma_t <= 0:
        return None
    intraday_return = None
    if intraday_first:
        intraday_return = (level / intraday_first - 1.0) * 100.0
    intraday_range = None
    if intraday_high and intraday_low and level > 0:
        intraday_range = (intraday_high - intraday_low) / level * 100.0
    overnight_gap = None
    if intraday_first and prev_day_last:
        overnight_gap = (intraday_first / prev_day_last - 1.0) * 100.0
    vix_change = None
    if vix_first is not None and vix_now is not None:
        vix_change = vix_now - vix_first
    relative_strength = 0.0
    if is_single_name and intraday_return is not None \
            and benchmark_intraday_return is not None:
        relative_strength = intraday_return - benchmark_intraday_return
    spread = 0.0
    if yes_bid is not None and yes_ask is not None:
        spread = max(0.0, yes_ask - yes_bid)
    features = {
        "bias": 1.0,
        "logit_market": _clip(_logit(market_yes)),
        "baseline_minus_market": _clip((baseline_yes - market_yes) * 4.0),
        "z_distance": _clip(math.log(level / strike) / sigma_t),
        "intraday_return": _clip(intraday_return or 0.0),
        "intraday_range": _clip(intraday_range or 0.0),
        "overnight_gap": _clip(overnight_gap or 0.0),
        "vix_change": _clip((vix_change or 0.0) / 5.0),
        "relative_strength": _clip(relative_strength),
        "spread": _clip(spread * 4.0, 0.0, 4.0),
        "sigma_daily": _clip(sigma_daily * 20.0, 0.0, 4.0),
        "hours_frac": _clip(hours_to_close / 6.5, 0.0, 1.0),
        "dow_frac": day.weekday() / 4.0 - 0.5,
        # Neutral 1.0 when the reference tables have not captured
        # yet: a missing vol regime must not fabricate a signal.
        "vol_ratio": _clip(vol_ratio if vol_ratio is not None else 1.0,
                           0.0, 4.0),
        # 1.0 = no earnings within the 30-day horizon (or index).
        "earnings_proximity": _clip(
            (earnings_days / 30.0) if earnings_days is not None else 1.0,
            0.0, 1.0),
        # Implied-vs-realized premium (iv30 / realized vol - 1);
        # neutral 0 when Cboe gave nothing for the day.
        "iv_premium": _clip(iv_premium or 0.0),
        "_path_present": {
            "intraday": intraday_return is not None,
            "range": intraday_range is not None,
            "gap": overnight_gap is not None,
            "vix": vix_change is not None,
            "vol_ratio": vol_ratio is not None,
            "earnings": earnings_days is not None,
            "iv": iv_premium is not None,
        },
    }
    return features


def feature_vector(features: dict) -> list[float]:
    return [float(features[name]) for name in FEATURE_NAMES]


def sgd_update(weights: list[float], vector: list[float], *,
               raw_prob: float, outcome: float,
               n_updates: int) -> tuple[list[float], float]:
    """One online logistic step with shrinkage to the market prior."""
    lr = 0.05 / (1.0 + n_updates / 100.0)
    prior = initial_weights()
    updated = []
    for i, (w, x) in enumerate(zip(weights, vector, strict=True)):
        grad = (raw_prob - outcome) * x
        if i != 0:  # bias is not shrunk
            grad += 0.01 * (w - prior[i])
        updated.append(_clip(w - lr * grad, -6.0, 6.0))
    return updated, lr


class StockLearner:
    """Shadow self-learning challenger over the baseline's markets."""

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
                conn.executescript(self._schema())
            self._ready = True

    def _schema(self) -> str:
        auto_id = self.store.database.auto_increment_primary_key
        return (_SCHEMA
                .replace("call_id INTEGER PRIMARY KEY",
                         f"call_id {auto_id}")
                .replace("update_id INTEGER PRIMARY KEY",
                         f"update_id {auto_id}"))

    # -- state ---------------------------------------------------------------

    def _state(self, conn, scope: str) -> dict:
        row = conn.execute(
            "SELECT * FROM rival_stock_learner_state WHERE scope=?",
            (scope,)).fetchone()
        if row is not None:
            item = dict(row)
            item["weights"] = json.loads(item["weights_json"])
            return item
        weights = initial_weights()
        conn.execute(
            "INSERT INTO rival_stock_learner_state (scope, weights_json,"
            " n_updates, disabled, updated_at) VALUES (?, ?, 0, 0, ?)",
            (scope, json.dumps(weights), _iso(datetime.now(UTC))))
        return {"scope": scope, "weights": weights, "n_updates": 0,
                "disabled": 0}

    def _globally_disabled(self, conn) -> bool:
        row = conn.execute(
            "SELECT disabled FROM rival_stock_learner_state"
            " WHERE scope='GLOBAL'").fetchone()
        return bool(row is not None and dict(row)["disabled"])

    # -- stored-data reads ---------------------------------------------------

    def _baseline_calls(self, window_label: str) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT c.*, m.venue, m.underlying, m.family, m.close_at"
                " FROM rival_stock_calls c"
                " JOIN rival_stock_markets m"
                "   ON m.market_key = c.market_key"
                " WHERE c.model='stock-baseline-v1' AND c.issued_window=?"
                " ORDER BY c.call_id", (window_label,)).fetchall()
        return [dict(r) for r in rows]

    def _day_path(self, symbol: str, day: date) -> dict:
        """First/high/low/last stored levels for a symbol on a day,
        plus the last level of the most recent earlier day."""
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT level, snapshot_at FROM"
                " rival_stock_underlying_snapshots WHERE underlying=?"
                " ORDER BY snapshot_at ASC", (symbol,)).fetchall()
        first = high = low = last = None
        prev_last = None
        for raw in rows:
            item = dict(raw)
            try:
                stamp = datetime.fromisoformat(str(item["snapshot_at"]))
            except ValueError:
                continue
            stamp_day = stamp.astimezone(ET).date()
            level = float(item["level"])
            if stamp_day == day:
                if first is None:
                    first = level
                high = level if high is None else max(high, level)
                low = level if low is None else min(low, level)
                last = level
            elif stamp_day < day:
                prev_last = level
        return {"first": first, "high": high, "low": low, "last": last,
                "prev_last": prev_last}

    def _book_at(self, market_key: int, moment: datetime):
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT yes_bid, yes_ask FROM rival_stock_market_snapshots"
                " WHERE market_key=? AND snapshot_at<=?"
                " ORDER BY snapshot_at DESC LIMIT 1",
                (market_key, _iso(moment))).fetchone()
        if row is None:
            return None, None
        item = dict(row)
        return item["yes_bid"], item["yes_ask"]

    # -- reference data (Phase B collection additions) -------------------------
    #
    # The audit found two inputs the lane used but never stored:
    # daily-close history (so realized vol exists at more than one
    # lookback) and earnings dates (so proximity, not just a
    # same-day blackout, is a feature). Both are captured once per
    # trading day from the same free public sources the lane
    # already uses (Yahoo chart, Nasdaq calendar), stored in small
    # tables with explicit retention, and read at issuance.

    async def capture_reference(self, client, *, day: date) -> dict:
        """Fetch daily bars (3mo), 30d earnings dates, and iv30.

        Network-only in this coroutine; every store write happens
        in ``_store_reference`` on a worker thread (the repo's
        no-sync-DB-in-coroutines rule).
        """
        import asyncio
        from datetime import timedelta
        from urllib.parse import quote

        from parlay_bot.perpetuals.stock_thresholds import (
            NASDAQ_BASE,
            NASDAQ_BROWSER_HEADERS,
            YAHOO_BASE,
            YAHOO_FALLBACK_BASE,
            YAHOO_UNDERLYINGS,
            parse_earnings_calendar,
        )

        self.initialize()
        bars_by_symbol: dict[str, list] = {}
        symbols = [symbol for _label, symbol in YAHOO_UNDERLYINGS]
        for symbol in symbols:
            bars: list[tuple[date, float]] = []
            for base in (YAHOO_BASE, YAHOO_FALLBACK_BASE):
                try:
                    response = await client.get(
                        f"{base}/{quote(symbol, safe='')}",
                        params={"interval": "1d", "range": "3mo"},
                        headers={"User-Agent": "Mozilla/5.0"})
                except Exception as exc:  # noqa: BLE001 - try mirror
                    _LOG.warning("stock daily-bar fetch failed"
                                 " symbol=%s error=%s", symbol,
                                 type(exc).__name__)
                    continue
                if response.status_code != 200:
                    continue
                payload = response.json()
                chart = payload.get("chart") if isinstance(
                    payload, dict) else None
                results = chart.get("result") if isinstance(
                    chart, dict) else None
                if isinstance(results, list) and results:
                    indicators = results[0].get("indicators") or {}
                    quotes = indicators.get("quote") or [{}]
                    raw = quotes[0].get("close") if quotes else None
                    stamps = results[0].get("timestamp") or []
                    for stamp, close in zip(stamps, raw or [],
                                            strict=False):
                        if isinstance(close, (int, float)) \
                                and isinstance(stamp, (int, float)):
                            bar_day = datetime.fromtimestamp(
                                float(stamp), UTC).astimezone(
                                    ET).date()
                            bars.append((bar_day, float(close)))
                if bars:
                    break
            if bars:
                bars_by_symbol[symbol] = bars
        names: set[str] = set()
        # Fail fast (2026-12-17): the Nasdaq endpoint hung with
        # 0 bytes, and with no per-request timeout below the
        # client's 30 s, no circuit-breaker, and one WARNING per
        # date, each restart re-ran a full 31-date sweep --
        # 31 warnings and up to ~15.5 min of stalled stock loop
        # per capture. Now: skip the sweep if today's capture
        # already stored rows, cap each request at 10 s, stop
        # after 2 consecutive failures keeping the partial
        # horizon, and log one summary WARNING. The hang itself
        # was Nasdaq's bot filter tarpitting the bare header
        # shape (measured 2026-12-18): the sweep sends the full
        # browser header set and parses data.rows via the shared
        # parser -- do not "simplify" either; the old
        # earningsCalendar key never existed in the payload, so
        # this sweep stored nothing on its successful days.
        if await asyncio.to_thread(self._earnings_captured_on, day):
            _LOG.info("stock earnings sweep skipped day=%s"
                      " already captured", day)
        else:
            fetched = 0
            consecutive_failures = 0
            first_error = None
            for offset in range(31):
                target = day + timedelta(days=offset)
                try:
                    response = await client.get(
                        NASDAQ_BASE + "/calendar/earnings",
                        params={"date": target.isoformat()},
                        headers=dict(NASDAQ_BROWSER_HEADERS),
                        timeout=10.0)
                    response.raise_for_status()
                    symbols = parse_earnings_calendar(response.json())
                    if symbols is None:
                        raise ValueError("unreadable earnings payload")
                except Exception as exc:  # noqa: BLE001 - partial
                    consecutive_failures += 1
                    if first_error is None:
                        first_error = type(exc).__name__
                    if consecutive_failures >= 2:
                        break
                    continue
                consecutive_failures = 0
                fetched += 1
                for symbol in symbols:
                    if symbol in SINGLE_NAMES:
                        names.add((symbol, target.isoformat()))
            if first_error is not None:
                _LOG.warning(
                    "stock earnings horizon fetch incomplete"
                    " day=%s fetched=%d/31 error=%s",
                    day, fetched, first_error)
        # (names are stored by _store_reference below)
        # Implied vol: Cboe delayed quotes iv30, one tiny request
        # per underlying (probe-verified keyless 2026-12-01; the
        # direct cdn-api host + Referer header is the working
        # pattern). A failure leaves no row and the feature stays
        # neutral -- never fabricated.
        iv_rows: dict[str, float] = {}
        for underlying, cboe_symbol in CBOE_IV_SYMBOL.items():
            try:
                response = await client.get(
                    f"{CBOE_QUOTES_BASE}/{cboe_symbol}.json",
                    headers={"User-Agent": "Mozilla/5.0",
                             "Accept": "application/json",
                             "Referer": "https://www.cboe.com/"})
                response.raise_for_status()
                payload = response.json()
            except Exception as exc:  # noqa: BLE001 - feature degrades
                _LOG.warning("stock iv30 fetch failed underlying=%s"
                             " error=%s", underlying,
                             type(exc).__name__)
                continue
            data = payload.get("data") if isinstance(
                payload, dict) else None
            iv30 = data.get("iv30") if isinstance(data, dict) else None
            if isinstance(iv30, (int, float)) and iv30 > 0:
                iv_rows[underlying] = float(iv30)
        return await asyncio.to_thread(
            self._store_reference, day, bars_by_symbol, names, iv_rows)

    def _earnings_captured_on(self, day: date) -> bool:
        """True if a capture already stored earnings rows today.

        ``fetched_at`` is a UTC ISO stamp; compare against ET
        midnight of ``day`` so a restart later the same ET day
        does not re-run the 31-date sweep. Runs on a worker
        thread (no-sync-DB-in-coroutines rule).
        """
        self.initialize()
        day_start = _iso(datetime(day.year, day.month, day.day,
                                  tzinfo=ET))
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM rival_stock_earnings_dates"
                " WHERE fetched_at>=? LIMIT 1",
                (day_start,)).fetchone()
        return row is not None

    def _store_reference(self, day: date, bars_by_symbol: dict,
                         earnings: set, iv_rows: dict) -> dict:
        """All capture writes + retention, on a worker thread."""
        from datetime import timedelta

        self.initialize()
        receipt = {"bars": 0, "earnings": 0, "iv": 0}
        stamp = _iso(datetime.now(UTC))
        with self._lock, self.store.connect() as conn:
            for symbol, bars in bars_by_symbol.items():
                for bar_day, close in bars:
                    conn.execute(
                        "INSERT INTO rival_stock_daily_bars"
                        " (underlying, day, close, source) VALUES"
                        " (?, ?, ?, 'yahoo_chart') ON CONFLICT"
                        " DO NOTHING",
                        (symbol, bar_day.isoformat(), close))
                receipt["bars"] += len(bars)
            for symbol, when in earnings:
                conn.execute(
                    "INSERT INTO rival_stock_earnings_dates"
                    " (underlying, earnings_date, fetched_at)"
                    " VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (symbol, when, stamp))
            receipt["earnings"] = len(earnings)
            for underlying, iv30 in iv_rows.items():
                conn.execute(
                    "INSERT INTO rival_stock_iv_snapshots"
                    " (underlying, day, captured_at, iv30, source)"
                    " VALUES (?, ?, ?, ?, 'cboe_delayed_quotes')"
                    " ON CONFLICT DO NOTHING",
                    (underlying, day.isoformat(), stamp, iv30))
            receipt["iv"] = len(iv_rows)
            # Retention: daily bars are the vol history -- 400 days
            # is ~14 symbols x 400 rows, trivially small, and
            # bounds the table. Earnings dates only matter
            # near-term; IV rows are one per underlying per day,
            # kept on the same 400d bound.
            cutoff_bars = (day - timedelta(days=400)).isoformat()
            cutoff_earn = (day - timedelta(days=7)).isoformat()
            conn.execute(
                "DELETE FROM rival_stock_daily_bars WHERE day<?",
                (cutoff_bars,))
            conn.execute(
                "DELETE FROM rival_stock_earnings_dates"
                " WHERE earnings_date<?", (cutoff_earn,))
            conn.execute(
                "DELETE FROM rival_stock_iv_snapshots WHERE day<?",
                (cutoff_bars,))
        return receipt

    def _iv_premium(self, underlying: str, day: date,
                    sigma_daily: float) -> float | None:
        """iv30 (percent) vs realized daily vol, as a premium ratio."""
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT iv30 FROM rival_stock_iv_snapshots WHERE"
                " underlying=? AND day<=? ORDER BY day DESC LIMIT 1",
                (underlying, day.isoformat())).fetchone()
        if row is None or not sigma_daily:
            return None
        iv30 = float(dict(row)["iv30"])
        if iv30 <= 0:
            return None
        return iv30 / 100.0 / sigma_daily - 1.0

    def _vol_ratio(self, symbol: str, day: date) -> float | None:
        """Short (5d) vs medium (21d) realized vol from stored bars."""
        from parlay_bot.perpetuals.stock_calls import (
            realized_vol_from_closes,
        )

        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT close FROM rival_stock_daily_bars WHERE"
                " underlying=? AND day<? ORDER BY day ASC",
                (symbol, day.isoformat())).fetchall()
        closes = [float(dict(r)["close"]) for r in rows]
        if len(closes) < 8:
            return None
        short = realized_vol_from_closes(closes[-6:])
        medium = realized_vol_from_closes(closes[-22:])
        if not short or not medium:
            return None
        return short / medium

    def _earnings_days(self, underlying: str, day: date) -> float | None:
        if underlying not in SINGLE_NAMES:
            return None
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT MIN(earnings_date) AS nxt FROM"
                " rival_stock_earnings_dates WHERE underlying=?"
                " AND earnings_date>=?",
                (underlying, day.isoformat())).fetchone()
        nxt = dict(row)["nxt"] if row is not None else None
        if not nxt:
            return None
        try:
            when = date.fromisoformat(str(nxt))
        except ValueError:
            return None
        return float((when - day).days)

    # -- shadow issuance -------------------------------------------------------

    async def issue_shadow(self, *, now: datetime,
                           window_label: str) -> dict:
        """Async entry: all store work runs on a worker thread."""
        import asyncio

        return await asyncio.to_thread(
            self._issue_shadow_sync, now, window_label)

    def _issue_shadow_sync(self, now: datetime,
                           window_label: str) -> dict:
        """Issue learner shadow calls mirroring one baseline window."""
        self.initialize()
        receipt: dict = {"issued": 0, "skipped": {}}
        with self.store.connect() as conn:
            if self._globally_disabled(conn):
                receipt["disabled"] = True
                return receipt
        day = now.astimezone(ET).date()
        baselines = self._baseline_calls(window_label)
        vix_path = self._day_path("^VIX", day)
        spy_path = self._day_path("SPY", day)
        spy_intraday = None
        if spy_path["first"]:
            spy_level = spy_path["last"] or spy_path["first"]
            spy_intraday = (spy_level / spy_path["first"] - 1.0) * 100.0
        for base in baselines:
            market_key = base["market_key"]

            def skip(reason: str, _k=market_key) -> None:
                receipt["skipped"][_k] = reason

            # Issuance guard (2026-12-19): never mirror a call once
            # its market has closed. The baseline carries the same
            # refusal in StockCalls.issue(); this keeps the shadow
            # lane from stamping a post-close issued_at onto a mirror
            # of a legitimate in-window call after a restart replay.
            try:
                close_at = datetime.fromisoformat(str(base["close_at"]))
            except (KeyError, TypeError, ValueError):
                close_at = None
            if close_at is not None and close_at.utcoffset() is not None \
                    and now >= close_at.astimezone(UTC):
                _LOG.error(
                    "stock learner issuance refused: market already "
                    "closed market_key=%s close_at=%s now=%s window=%s",
                    market_key, base["close_at"], _iso(now), window_label)
                skip("market_closed")
                continue
            try:
                base_features = json.loads(base["features_json"] or "{}")
            except (TypeError, ValueError):
                skip("baseline_features_unreadable")
                continue
            if base_features.get("reference_kind") == "session_first_stamp":
                skip("fallback_reference_excluded")
                continue
            symbol = base_features.get("yahoo_symbol") or base["underlying"]
            path = self._day_path(symbol, day)
            yes_bid, yes_ask = self._book_at(market_key, now)
            vol_ratio = self._vol_ratio(symbol, day)
            earnings_days = self._earnings_days(base["underlying"], day)
            iv_premium = self._iv_premium(
                base["underlying"], day,
                float(base_features["sigma_daily"]))
            features = build_features(
                market_yes=float(base["market_yes_at_issue"]),
                baseline_yes=float(base["probability_yes"]),
                level=float(base["underlying_level"]),
                strike=float(base["strike_used"]),
                sigma_daily=float(base_features["sigma_daily"]),
                hours_to_close=float(base_features["hours_to_close"]),
                day=day,
                intraday_first=path["first"], intraday_high=path["high"],
                intraday_low=path["low"], prev_day_last=path["prev_last"],
                vix_first=vix_path["first"], vix_now=vix_path["last"],
                benchmark_intraday_return=spy_intraday,
                yes_bid=yes_bid, yes_ask=yes_ask,
                is_single_name=base["underlying"] in SINGLE_NAMES,
                vol_ratio=vol_ratio, earnings_days=earnings_days,
                iv_premium=iv_premium)
            if features is None:
                skip("incomplete_features")
                continue
            scopes = (f"{base['venue']}:{base['underlying']}",
                      f"{base['venue']}:ALL")
            vector = feature_vector(features)
            raw_by_scope = {}
            blended_by_scope = {}
            with self.store.connect() as conn:
                for scope in scopes:
                    state = self._state(conn, scope)
                    raw = _sigmoid(sum(
                        w * x for w, x in zip(
                            state["weights"], vector, strict=True)))
                    alpha = state["n_updates"] / (
                        state["n_updates"] + BLEND_PRIOR)
                    blended_by_scope[scope] = (
                        alpha * raw + (1.0 - alpha)
                        * float(base["market_yes_at_issue"]))
                    raw_by_scope[scope] = raw
            # The recorded call carries the per-underlying scope's
            # probability (the pooled scope learns from the same call
            # but the underlying scope is the primary read).
            primary = scopes[0]
            prob_yes = min(0.99, max(0.01, blended_by_scope[primary]))
            features_out = dict(features)
            features_out["scopes"] = {
                s: {"raw": raw_by_scope[s], "blended": blended_by_scope[s]}
                for s in scopes}
            features_json = json.dumps(features_out, sort_keys=True)
            values = (
                base["call_id"], market_key, base["venue"],
                base["underlying"], base["family"], _iso(now),
                window_label, "yes" if prob_yes >= 0.5 else "no",
                prob_yes, raw_by_scope[primary],
                float(base["market_yes_at_issue"]),
                float(base["probability_yes"]), features_json,
                hashlib.sha256(features_json.encode()).hexdigest())
            with self._lock, self.store.connect() as conn:
                landed = conn.execute(
                    "INSERT INTO rival_stock_learner_calls ("
                    + ", ".join(_CALL_COLUMNS) + ") VALUES ("
                    + ", ".join("?" for _ in _CALL_COLUMNS)
                    + ") ON CONFLICT DO NOTHING RETURNING call_id",
                    values).fetchall()
            if landed:
                receipt["issued"] += 1
            else:
                skip("already_issued")
        return receipt

    # -- learning ----------------------------------------------------------------

    def learn(self, *, now: datetime | None = None) -> dict:
        """Consume newly graded baseline outcomes and update weights.

        A learner call is consumed exactly once (its outcome columns
        are the consumption mark). Pushes (outcome 0.5), fallback
        references (never issued), and calls with unreadable
        features are skipped by construction.
        """
        self.initialize()
        now = now or datetime.now(UTC)
        receipt: dict = {"updated_calls": 0, "scope_updates": 0,
                         "killed": False}
        with self.store.connect() as conn:
            pending = [dict(r) for r in conn.execute(
                "SELECT lc.*, g.outcome_value AS grade_outcome FROM"
                " rival_stock_learner_calls lc"
                " JOIN rival_stock_grades g"
                "   ON g.call_id = lc.baseline_call_id"
                " WHERE lc.outcome_value IS NULL"
                "   AND g.outcome_value IN (0.0, 1.0)"
                " ORDER BY lc.call_id")]
        for call in pending:
            try:
                features = json.loads(call["features_json"] or "{}")
                vector = feature_vector(features)
            except (TypeError, ValueError, KeyError):
                continue
            outcome = float(call["grade_outcome"])
            scopes = (f"{call['venue']}:{call['underlying']}",
                      f"{call['venue']}:ALL")
            with self._lock, self.store.connect() as conn:
                for scope in scopes:
                    state = self._state(conn, scope)
                    raw = _sigmoid(sum(
                        w * x for w, x in zip(
                            state["weights"], vector, strict=True)))
                    before = state["weights"]
                    after, lr = sgd_update(
                        before, vector, raw_prob=raw, outcome=outcome,
                        n_updates=int(state["n_updates"]))
                    conn.execute(
                        "INSERT INTO rival_stock_learner_updates (at,"
                        " scope, learner_call_id, outcome_value,"
                        " learning_rate, weights_before, weights_after)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (_iso(now), scope, call["call_id"], outcome, lr,
                         json.dumps(before), json.dumps(after)))
                    conn.execute(
                        "UPDATE rival_stock_learner_state SET"
                        " weights_json=?, n_updates=n_updates+1,"
                        " updated_at=? WHERE scope=?",
                        (json.dumps(after), _iso(now), scope))
                    receipt["scope_updates"] += 1
                brier_learner = (float(call["probability_yes"])
                                 - outcome) ** 2
                brier_market = (float(call["market_yes_at_issue"])
                                - outcome) ** 2
                conn.execute(
                    "UPDATE rival_stock_learner_calls SET"
                    " outcome_value=?, graded_at=?, brier_learner=?,"
                    " brier_market=? WHERE call_id=?",
                    (outcome, _iso(now), brier_learner, brier_market,
                     call["call_id"]))
            receipt["updated_calls"] += 1
        receipt["killed"] = self._kill_switch_check(now)
        self._prune_updates(now)
        return receipt

    def _kill_switch_check(self, now: datetime) -> bool:
        with self.store.connect() as conn:
            if self._globally_disabled(conn):
                return True
            venues = [dict(r)["venue"] for r in conn.execute(
                "SELECT DISTINCT venue FROM rival_stock_learner_calls")]
            tripped = False
            for venue in venues:
                rows = [dict(r) for r in conn.execute(
                    "SELECT brier_learner, brier_market FROM"
                    " rival_stock_learner_calls WHERE venue=?"
                    " AND outcome_value IS NOT NULL"
                    " ORDER BY call_id DESC LIMIT ?",
                    (venue, KILL_MIN_GRADED))]
                if len(rows) < KILL_MIN_GRADED:
                    continue
                gap = (sum(r["brier_learner"] for r in rows)
                       - sum(r["brier_market"] for r in rows)) / len(rows)
                if gap > KILL_BRIER_GAP:
                    conn.execute(
                        "INSERT INTO rival_stock_learner_state (scope,"
                        " weights_json, n_updates, disabled, updated_at)"
                        " VALUES ('GLOBAL', ?, 0, 1, ?)"
                        " ON CONFLICT(scope) DO UPDATE SET disabled=1,"
                        " updated_at=excluded.updated_at",
                        (json.dumps(initial_weights()), _iso(now)))
                    _LOG.error(
                        "stock learner kill switch tripped venue=%s"
                        " brier_gap=%.4f over last %d graded calls",
                        venue, gap, len(rows))
                    tripped = True
            return tripped

    def _prune_updates(self, now: datetime) -> None:
        cutoff = _iso(datetime.fromtimestamp(
            now.timestamp() - UPDATES_RETENTION_DAYS * 86400, UTC))
        with self._lock, self.store.connect() as conn:
            conn.execute(
                "DELETE FROM rival_stock_learner_updates WHERE at<?",
                (cutoff,))

    # -- reads -------------------------------------------------------------------

    def calls(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_stock_learner_calls ORDER BY call_id")]

    def states(self) -> list[dict]:
        self.initialize()
        with self.store.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rival_stock_learner_state ORDER BY scope")]


__all__ = [
    "FEATURE_NAMES",
    "MODEL",
    "StockLearner",
    "build_features",
    "feature_vector",
    "initial_weights",
    "sgd_update",
]
