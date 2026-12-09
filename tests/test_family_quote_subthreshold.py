"""Sub-threshold band recorder: both-CASH forecasts get entry/exit
quotes in their own table so the 56/44 sensitivity question becomes
measurable, while the main table the promotion gate reads is untouched.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from parlay_bot.perpetuals.family_quotes import (
    SUBTHRESHOLD_TABLE,
    FamilyQuoteShadow,
)
from parlay_bot.perpetuals.live_quotes import PerpReferenceBook
from parlay_bot.perpetuals.model_competition import ShadowModelCompetition

MAIN_TABLE = "rival_family_quote_shadow"


def _book(at, *, quantity=10, bid=102., ask=102.1):
    return PerpReferenceBook(
        asset="BTC", venue="hyperliquid", bid=bid, ask=ask,
        bid_quantity=quantity, ask_quantity=quantity,
        exchange_at=at, received_at=at,
    )


def _forecast(conn, family, *, issued, target, probability=.52, incumbent=.5):
    conn.execute(
        """INSERT INTO rival_model_shadow_forecasts
           (venue,contract,quote,asset,horizon_minutes,family,
            reference_opened_at,issued_at,target_opened_at,probability_up,
            incumbent_up,baseline_up,training_count,training_sha256)
           VALUES ('hyperliquid','BTC','USDC','BTC',15,?,?,?,?,?,?,.5,200,?)""",
        (family, (target-timedelta(minutes=15)).isoformat(), issued.isoformat(),
         target.isoformat(), probability, incumbent, "a"*64),
    )


def _observer(store):
    ShadowModelCompetition(store).initialize()
    observer = FamilyQuoteShadow(store)
    observer.initialize()
    return observer


def _rows(store, table):
    with store.connect() as conn:
        return conn.execute(f"SELECT * FROM {table}").fetchall()


def test_both_cash_forecast_recorded_only_in_subthreshold_table(learning_store):
    now = datetime.now(UTC).replace(microsecond=0)
    observer = _observer(learning_store)
    target = now+timedelta(minutes=10)
    with learning_store.connect() as conn:
        _forecast(conn, "lab_band", issued=now-timedelta(seconds=30),
                  target=target, probability=.52, incumbent=.47)
    result = observer.observe(_book(now), now=now)
    assert result["opened"] == 0
    assert result["sub_opened"] == 1
    assert _rows(learning_store, MAIN_TABLE) == []
    rows = _rows(learning_store, SUBTHRESHOLD_TABLE)
    assert len(rows) == 1
    row = rows[0]
    assert row["family"] == "lab_band"
    assert row["challenger_side"] == "CASH"
    assert row["incumbent_side"] == "CASH"
    assert row["challenger_up"] == .52
    assert row["incumbent_up"] == .47
    assert row["entry_bid"] == 102.
    assert row["entry_ask"] == 102.1
    assert row["entry_at"] == now.isoformat()
    assert row["state"] == "OPEN"


def test_threshold_forecast_stays_in_main_table_only(learning_store):
    now = datetime.now(UTC).replace(microsecond=0)
    observer = _observer(learning_store)
    target = now+timedelta(minutes=10)
    with learning_store.connect() as conn:
        _forecast(conn, "lab_long", issued=now-timedelta(seconds=30),
                  target=target, probability=.65, incumbent=.5)
        _forecast(conn, "lab_short", issued=now-timedelta(seconds=30),
                  target=target, probability=.40, incumbent=.5)
    result = observer.observe(_book(now), now=now)
    assert result["opened"] == 2
    assert result["sub_opened"] == 0
    assert _rows(learning_store, SUBTHRESHOLD_TABLE) == []
    families = {row["family"] for row in _rows(learning_store, MAIN_TABLE)}
    assert families == {"lab_long", "lab_short"}


def test_mixed_pair_is_not_a_subthreshold_row(learning_store):
    # One side beyond the threshold: the main pass owns it, even though
    # the other side is CASH.
    now = datetime.now(UTC).replace(microsecond=0)
    observer = _observer(learning_store)
    target = now+timedelta(minutes=10)
    with learning_store.connect() as conn:
        _forecast(conn, "lab_mixed", issued=now-timedelta(seconds=30),
                  target=target, probability=.5, incumbent=.70)
    result = observer.observe(_book(now), now=now)
    assert result["opened"] == 1
    assert result["sub_opened"] == 0
    assert _rows(learning_store, SUBTHRESHOLD_TABLE) == []


def test_subthreshold_exit_quote_recorded_with_cash_placeholder_gross(learning_store):
    now = datetime.now(UTC).replace(microsecond=0)
    observer = _observer(learning_store)
    target = now+timedelta(minutes=10)
    with learning_store.connect() as conn:
        _forecast(conn, "lab_band", issued=now-timedelta(seconds=30),
                  target=target, probability=.50, incumbent=.55)
    assert observer.observe(_book(now), now=now)["sub_opened"] == 1
    # target_close_at is target_opened_at + 5 minutes.
    close_at = target+timedelta(minutes=5)
    result = observer.observe(
        _book(close_at, bid=103., ask=103.1), now=close_at)
    assert result["sub_closed"] == 1
    rows = _rows(learning_store, SUBTHRESHOLD_TABLE)
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "EXIT_QUOTED"
    assert row["exit_bid"] == 103.
    assert row["exit_ask"] == 103.1
    # CASH placeholder by convention: stored gross is 0.0 and is never a
    # return; any candidate-threshold gross is recomputed from the
    # saved entry/exit quotes.
    assert row["challenger_gross_bps"] == 0.0
    assert row["incumbent_gross_bps"] == 0.0
    assert _rows(learning_store, MAIN_TABLE) == []


def test_subthreshold_row_expires_like_a_main_row(learning_store):
    now = datetime.now(UTC).replace(microsecond=0)
    observer = _observer(learning_store)
    target = now+timedelta(minutes=10)
    with learning_store.connect() as conn:
        _forecast(conn, "lab_band", issued=now-timedelta(seconds=30),
                  target=target, probability=.51, incumbent=.49)
    assert observer.observe(_book(now), now=now)["sub_opened"] == 1
    assert observer.expire(now=now+timedelta(minutes=30)) == 1
    rows = _rows(learning_store, SUBTHRESHOLD_TABLE)
    assert rows[0]["state"] == "MISSED_EXIT"


def test_gate_never_reads_the_subthreshold_table():
    governance = (
        Path(__file__).resolve().parents[1]
        / "src" / "parlay_bot" / "perpetuals" / "family_governance.py"
    ).read_text()
    assert SUBTHRESHOLD_TABLE not in governance
    assert "rival_family_quote_shadow" in governance
