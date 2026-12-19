"""Matched-venue quote shadow for each learned model family.

No candle is a fill; no order is placed. Both candidate and incumbent are
priced against the SAME timestamped source book and same exit opportunity.
Absent quotes and missed exits are tracked as missing, not zero-cost wins.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.live_quotes import SUPPORTED_QUOTE_SOURCES, quote_identity
from parlay_bot.perpetuals.model_competition import CHALLENGER_PREFIXES, FAMILIES
from parlay_bot.perpetuals.profit_proof import (
    ENTRY_GRACE,
    EXIT_GRACE,
    NOTIONAL_USDT,
)

SCORE_THRESHOLD = .56
MAX_ROWS = 60

# Sub-threshold band recorder (owner-adopted 2026-12-08, Correction 5
# rider): forecasts whose challenger AND incumbent probabilities both
# sit strictly inside (1 - SCORE_THRESHOLD, SCORE_THRESHOLD) are CASH
# on both sides, so the main pass never records their quotes in the
# main table — the 56/44 sensitivity question is unmeasurable from
# saved data without them. They are recorded here instead, in a table
# with an identical schema, so the promotion gate's reads of the main
# table (coverage denominator, after-cost legs) stay byte-identical.
# SCORE_THRESHOLD itself is unchanged. Disposal: wholesale deletion
# only after the sensitivity read AND the owner's decision on the
# constant are recorded — never thinning (see
# docs/RECORDER_TABLE_RETENTION.md); this table is deliberately NOT
# in retention.py's aged quote-evidence deletion.
SUBTHRESHOLD_TABLE = "rival_family_quote_shadow_subthreshold"


def supports_quote_source(venue: str, currency: str) -> bool:
    """Only sources with genuine on-host bid/ask observation support."""
    return (venue, currency) in SUPPORTED_QUOTE_SOURCES


def identity(quote):
    return quote_identity(quote)


def side(probability: float) -> str:
    if not math.isfinite(probability) or not 0 < probability < 1:
        raise ValueError("invalid model probability")
    if probability >= SCORE_THRESHOLD:
        return "LONG"
    if probability <= 1 - SCORE_THRESHOLD:
        return "SHORT"
    return "CASH"


def gross_bps(row, quote, side_key: str) -> float:
    if side_key == "CASH":
        return 0.0
    if side_key == "LONG":
        return (float(quote.bid)/float(row["entry_ask"])-1)*10000
    if side_key == "SHORT":
        return (float(row["entry_bid"])-float(quote.ask))/float(row["entry_bid"])*10000
    raise ValueError("invalid quoted side")


class FamilyQuoteShadow:
    def __init__(self, store):
        self.store = store
        self._initialized = False

    def initialize(self):
        if self._initialized:
            return
        with self.store.connect() as conn:
            conn.executescript("""CREATE TABLE IF NOT EXISTS rival_family_quote_shadow (
                venue TEXT NOT NULL,contract TEXT NOT NULL,quote TEXT NOT NULL,
                asset TEXT NOT NULL,horizon_minutes INTEGER NOT NULL,
                family TEXT NOT NULL,reference_opened_at TEXT NOT NULL,
                issued_at TEXT NOT NULL,target_close_at TEXT NOT NULL,
                training_sha256 TEXT NOT NULL,
                challenger_up DOUBLE PRECISION NOT NULL,
                incumbent_up DOUBLE PRECISION NOT NULL,
                challenger_side TEXT NOT NULL,incumbent_side TEXT NOT NULL,
                entry_at TEXT NOT NULL,entry_bid DOUBLE PRECISION NOT NULL,
                entry_ask DOUBLE PRECISION NOT NULL,quantity DOUBLE PRECISION NOT NULL,
                state TEXT NOT NULL,exit_at TEXT,exit_bid DOUBLE PRECISION,
                exit_ask DOUBLE PRECISION,challenger_gross_bps DOUBLE PRECISION,
                incumbent_gross_bps DOUBLE PRECISION,
                PRIMARY KEY(venue,contract,quote,horizon_minutes,family,reference_opened_at)
            );
            CREATE INDEX IF NOT EXISTS idx_rival_family_quote_exit
              ON rival_family_quote_shadow(state,target_close_at);
            CREATE INDEX IF NOT EXISTS idx_rival_family_quote_retention
              ON rival_family_quote_shadow(state,issued_at);
            CREATE INDEX IF NOT EXISTS idx_rival_family_quote_source
              ON rival_family_quote_shadow(asset,venue,contract,quote,
                  horizon_minutes,family,target_close_at);
            CREATE TABLE IF NOT EXISTS rival_family_quote_shadow_subthreshold (
                venue TEXT NOT NULL,contract TEXT NOT NULL,quote TEXT NOT NULL,
                asset TEXT NOT NULL,horizon_minutes INTEGER NOT NULL,
                family TEXT NOT NULL,reference_opened_at TEXT NOT NULL,
                issued_at TEXT NOT NULL,target_close_at TEXT NOT NULL,
                training_sha256 TEXT NOT NULL,
                challenger_up DOUBLE PRECISION NOT NULL,
                incumbent_up DOUBLE PRECISION NOT NULL,
                challenger_side TEXT NOT NULL,incumbent_side TEXT NOT NULL,
                entry_at TEXT NOT NULL,entry_bid DOUBLE PRECISION NOT NULL,
                entry_ask DOUBLE PRECISION NOT NULL,quantity DOUBLE PRECISION NOT NULL,
                state TEXT NOT NULL,exit_at TEXT,exit_bid DOUBLE PRECISION,
                exit_ask DOUBLE PRECISION,challenger_gross_bps DOUBLE PRECISION,
                incumbent_gross_bps DOUBLE PRECISION,
                PRIMARY KEY(venue,contract,quote,horizon_minutes,family,reference_opened_at)
            );
            CREATE INDEX IF NOT EXISTS idx_rival_family_quote_sub_exit
              ON rival_family_quote_shadow_subthreshold(state,target_close_at);
            CREATE INDEX IF NOT EXISTS idx_rival_family_quote_sub_source
              ON rival_family_quote_shadow_subthreshold(asset,venue,contract,quote,
                  horizon_minutes,family,target_close_at);
            """)
        self._initialized = True

    def observe(self, quote, *, now=None):
        clock = now or datetime.now(UTC)
        if clock.utcoffset() is None:
            raise ValueError("naive quote observation")
        clock = clock.astimezone(UTC)
        quote.validate(now=clock)
        venue, contract, currency = identity(quote)
        self.initialize()
        with self.store.connect() as conn:
            data = self._observe_table(
                conn, quote, clock, venue, contract, currency,
                "rival_family_quote_shadow", subthreshold=False)
            sub = self._observe_table(
                conn, quote, clock, venue, contract, currency,
                SUBTHRESHOLD_TABLE, subthreshold=True)
        data.update({"sub_" + key: value for key, value in sub.items()})
        return data

    def _observe_table(self, conn, quote, clock, venue, contract, currency,
                       table, *, subthreshold):
        # `table` is one of the two fixed internal names above, never
        # caller input; it is interpolated only because SQL table names
        # cannot be bound parameters.
        data = {"opened":0,"closed":0,"missed":0}
        data["missed"] = conn.execute(
            f"""UPDATE {table} SET state='MISSED_EXIT'
               WHERE venue=? AND contract=? AND quote=? AND asset=?
                AND state='OPEN' AND target_close_at<?""",
            (venue,contract,currency,quote.asset,
             (clock-EXIT_GRACE).isoformat()),
        ).rowcount
        exits = conn.execute(
            f"""SELECT * FROM {table}
               WHERE venue=? AND contract=? AND quote=? AND asset=?
                AND state='OPEN' AND target_close_at<=?
                AND target_close_at>=? AND entry_at<? AND quantity<=?
               ORDER BY target_close_at,family,reference_opened_at LIMIT ?""",
            (venue,contract,currency,quote.asset,quote.exchange_at.isoformat(),
             (quote.exchange_at-EXIT_GRACE).isoformat(),quote.exchange_at.isoformat(),
             min(float(quote.bid_quantity),float(quote.ask_quantity)),MAX_ROWS),
        ).fetchall()
        for row in exits:
            entry=datetime.fromisoformat(row["entry_at"])
            if (entry >= quote.exchange_at
                    or float(row["quantity"]) >
                    min(float(quote.bid_quantity),float(quote.ask_quantity))):
                continue
            challenger = gross_bps(row,quote,str(row["challenger_side"]))
            incumbent = gross_bps(row,quote,str(row["incumbent_side"]))
            if not all(map(math.isfinite,(challenger,incumbent))):
                continue
            data["closed"] += conn.execute(
                f"""UPDATE {table} SET state='EXIT_QUOTED',
                   exit_at=?,exit_bid=?,exit_ask=?,challenger_gross_bps=?,
                   incumbent_gross_bps=?
                   WHERE venue=? AND contract=? AND quote=? AND horizon_minutes=?
                    AND family=? AND reference_opened_at=? AND state='OPEN'""",
                (quote.exchange_at.isoformat(),quote.bid,quote.ask,
                 challenger,incumbent,venue,contract,currency,
                 row["horizon_minutes"],row["family"],row["reference_opened_at"]),
            ).rowcount
        # Apply the existing eligibility rules BEFORE the batch limit.
        # Re-reading an already captured/cash/unsupported/closed first
        # batch otherwise starves later families for the entire 90s window.
        family_sql = "s.family IN (" + ",".join("?" for _ in FAMILIES) + ")"
        family_sql += " OR " + " OR ".join(
            "substr(s.family,1,?)=?" for _ in CHALLENGER_PREFIXES
        )
        family_params = (*FAMILIES, *(
            value for prefix in CHALLENGER_PREFIXES for value in (len(prefix),prefix)
        ))
        if subthreshold:
            band_sql = """AND s.probability_up<? AND s.probability_up>?
                    AND s.incumbent_up<? AND s.incumbent_up>?"""
        else:
            band_sql = """AND (s.probability_up>=? OR s.probability_up<=?
                    OR s.incumbent_up>=? OR s.incumbent_up<=?)"""
        issued = conn.execute(
            """SELECT s.venue,s.contract,s.quote,s.asset,s.horizon_minutes,s.family,
                      s.reference_opened_at,s.issued_at,s.target_opened_at,
                      s.training_sha256,s.probability_up,s.incumbent_up
               FROM rival_model_shadow_forecasts s
               WHERE s.venue=? AND s.contract=? AND s.quote=? AND s.asset=?
                AND s.issued_at>=? AND s.issued_at<=?
                AND s.target_opened_at>?
                """ + band_sql + """
                AND length(s.family)<=64 AND (""" + family_sql + """ )
                AND NOT EXISTS (
                    SELECT 1 FROM """ + table + """ q
                    WHERE q.venue=s.venue AND q.contract=s.contract AND q.quote=s.quote
                      AND q.horizon_minutes=s.horizon_minutes AND q.family=s.family
                      AND q.reference_opened_at=s.reference_opened_at)
               ORDER BY s.issued_at,s.horizon_minutes,s.family,s.reference_opened_at
               LIMIT ?""",
            (venue,contract,currency,quote.asset,
             (quote.exchange_at-ENTRY_GRACE).isoformat(),
             quote.exchange_at.isoformat(),
             (quote.exchange_at-timedelta(minutes=5)).isoformat(),
             SCORE_THRESHOLD,1-SCORE_THRESHOLD,SCORE_THRESHOLD,1-SCORE_THRESHOLD,
             *family_params,MAX_ROWS),
        ).fetchall()
        for row in issued:
            at=datetime.fromisoformat(row["issued_at"])
            target=datetime.fromisoformat(row["target_opened_at"])+timedelta(minutes=5)
            if (at > quote.exchange_at or
                    quote.exchange_at > at+ENTRY_GRACE or quote.exchange_at>=target):
                continue
            challenger = side(float(row["probability_up"]))
            incumbent = side(float(row["incumbent_up"]))
            if subthreshold:
                if challenger!="CASH" or incumbent!="CASH":
                    continue
            elif challenger=="CASH" and incumbent=="CASH":
                continue
            qty=NOTIONAL_USDT / float(quote.ask)
            if qty>min(float(quote.bid_quantity),float(quote.ask_quantity)):
                continue
            data["opened"] += conn.execute(
                f"""INSERT INTO {table}
                   (venue,contract,quote,asset,horizon_minutes,family,
                    reference_opened_at,issued_at,target_close_at,
                    training_sha256,challenger_up,incumbent_up,
                    challenger_side,incumbent_side,
                    entry_at,entry_bid,entry_ask,quantity,state)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT DO NOTHING""",
                (venue,contract,currency,quote.asset,row["horizon_minutes"],
                 row["family"],row["reference_opened_at"],at.isoformat(),
                 target.isoformat(),row["training_sha256"],
                 row["probability_up"],row["incumbent_up"],
                 challenger,incumbent,quote.exchange_at.isoformat(),
                 quote.bid,quote.ask,qty,"OPEN"),
            ).rowcount
        return data

    def expire(self, *, now=None):
        clock=now or datetime.now(UTC)
        if clock.utcoffset() is None:
            raise ValueError("naive quote clock")
        self.initialize()
        expired=0
        with self.store.connect() as conn:
            for table in ("rival_family_quote_shadow", SUBTHRESHOLD_TABLE):
                expired += conn.execute(
                    f"""UPDATE {table} SET state='MISSED_EXIT'
                       WHERE state='OPEN' AND target_close_at<?""",
                    ((clock.astimezone(UTC)-EXIT_GRACE).isoformat(),),
                ).rowcount
        return expired
