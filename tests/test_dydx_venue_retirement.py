"""Owner-ordered retirement of the dYdX venue from shadow issuance (2026-12-21).

dYdX's settlement leg never closed the loop: at the order its shadow
pool measured 6,330 unsettled rows -- 100% of the platform's unsettled
shadow backlog -- plus 2,026 hollow rows that can never be graded.
The drop retires the venue at the issuance funnel
(``ShadowModelCompetition.issue()``, the one entry every issuance path
funnels through) and purges the terminal rows under the drop runbook;
graded rows stay as history. These tests pin the code half:

* the retired-venue set is exactly {"dydx"} and the predicate is
  venue-exact and case-insensitive;
* issue() writes no shadow rows for a retired venue -- not for the
  base competition pair, not for a live challenger riding the call;
* issue() on a live venue writes exactly as before, proving the guard
  stops the venue, not the funnel.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.forward_audit import ForwardAccuracyMonitor
from parlay_bot.perpetuals.market_store import PerpetualMarketStore
from parlay_bot.perpetuals.model_competition import (
    RETIRED_SHADOW_VENUES,
    ShadowModelCompetition,
    shadow_venue_retired,
)


def test_the_retired_venue_set_is_exact():
    assert RETIRED_SHADOW_VENUES == frozenset(("dydx",))


def test_only_dydx_is_retired():
    assert shadow_venue_retired("dydx")
    assert shadow_venue_retired("DYDX")
    for venue in ("hyperliquid", "bitget", "gate", "okx", "kucoin",
                  "deribit", "binance", "bybit", "lighter", "phemex"):
        assert not shadow_venue_retired(venue), venue


# --- Issuance ---------------------------------------------------------------


def _issue(comp, conn, *, venue, prepared_predictions=None, challengers=()):
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)
    opened = now - timedelta(minutes=5)
    return comp.issue(
        conn, samples=[], features=(0.25,) * 10, now=now,
        venue=venue, contract="BTC", quote="USDC", asset="BTC",
        horizon=5, reference_opened_at=opened,
        target_opened_at=opened + timedelta(minutes=5),
        issued_at=now - timedelta(seconds=20),
        incumbent_up=0.6, baseline_up=0.45,
        challengers=challengers,
        prepared={"predictions": prepared_predictions or {},
                  "training_count": 0, "fingerprint": "0" * 64},
    )


def _issued_rows(hot):
    with hot.connect() as conn:
        return [(row["venue"], row["family"]) for row in conn.execute(
            "SELECT venue, family FROM rival_model_shadow_forecasts "
            "ORDER BY venue, family")]


def _competition(hot):
    ForwardAccuracyMonitor(PerpetualMarketStore(hot)).initialize()
    comp = ShadowModelCompetition(hot)
    comp.initialize()
    return comp


def test_dydx_issues_no_shadow_rows(learning_store):
    """A live challenger family and the base pair both enter through
    predictions/challengers on the same call: on a retired venue the
    whole call writes nothing."""
    hot = learning_store
    comp = _competition(hot)
    live = {"family": "flow_v1", "probability": 0.55,
            "training_rows": 10, "model_sha256": "e" * 64}
    with hot.connect() as conn:
        assert _issue(comp, conn, venue="dydx", challengers=(live,),
                      prepared_predictions={"gaussian_nb_v1": 0.55}) == 0
    assert _issued_rows(hot) == []


def test_a_live_venue_on_the_same_shape_still_issues(learning_store):
    """The guard is venue-exact: the identical call on a live venue
    writes its rows as before."""
    hot = learning_store
    comp = _competition(hot)
    live = {"family": "flow_v1", "probability": 0.55,
            "training_rows": 10, "model_sha256": "e" * 64}
    with hot.connect() as conn:
        assert _issue(comp, conn, venue="hyperliquid",
                      challengers=(live,)) == 1
    assert _issued_rows(hot) == [("hyperliquid", "flow_v1")]
