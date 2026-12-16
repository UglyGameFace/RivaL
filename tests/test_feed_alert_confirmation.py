"""A feed that misses one check is a warning; still failing 10 minutes on, an alert.

RIVAL-13/14: okx and gate BTC each missed a single check and cleared on the
next; with per-alert Sentry issues every such blip emailed the owner.
"""
from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from parlay_bot.perpetuals.runtime_health import RuntimeHealthMonitor
from parlay_bot.storage.hot import SQLiteHotStore

FEED = "feed:okx:BTC"


@pytest.fixture
def monitor(tmp_path):
    store = SQLiteHotStore(tmp_path / "alerts.sqlite")
    yield RuntimeHealthMonitor(store)
    store.close()


def _errors(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno >= logging.ERROR and "HEALTH ALERT" in r.getMessage()]


def test_a_one_check_blip_never_becomes_an_alert(monitor, caplog):
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING, logger="parlay_bot.perpetuals.runtime_health"):
        monitor.publish({FEED: "no verified fresh completed candle"}, now=t0)
        monitor.publish({}, now=t0 + timedelta(minutes=2))          # caught up
    assert _errors(caplog) == []
    assert any("HEALTH ALERT feed:okx:BTC" in r.getMessage() for r in caplog.records
               if r.levelno == logging.WARNING)


def test_a_real_outage_alerts_once_after_ten_minutes(monitor, caplog):
    t0 = monitor.started_at + timedelta(minutes=30)
    fault = {FEED: "no verified fresh completed candle"}
    with caplog.at_level(logging.WARNING, logger="parlay_bot.perpetuals.runtime_health"):
        for minutes in (0, 2, 4, 8):
            monitor.publish(fault, now=t0 + timedelta(minutes=minutes))
        assert _errors(caplog) == []
        monitor.publish(fault, now=t0 + timedelta(minutes=10))
        monitor.publish(fault, now=t0 + timedelta(minutes=12))
        assert _errors(caplog) == [(
            "RivaL HEALTH ALERT feed:okx:BTC: no verified fresh completed candle "
            "(still failing after 10 min)")]
        # Recovered, then failing again: a fresh 10-minute wait, then one alert.
        monitor.publish({}, now=t0 + timedelta(minutes=14))
        monitor.publish(fault, now=t0 + timedelta(minutes=16))
        monitor.publish(fault, now=t0 + timedelta(minutes=27))
    assert len(_errors(caplog)) == 2


def test_other_faults_still_alert_at_once(monitor, caplog):
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING, logger="parlay_bot.perpetuals.runtime_health"):
        monitor.publish({"learning_stalled": "last completed cycle 20m ago"}, now=t0)
    assert _errors(caplog) == ["RivaL HEALTH ALERT learning_stalled: last completed cycle 20m ago"]


BINANCE_BLOCKED = {("feed:binance:BTC"): (
    "source=blocked failures=63 no verified fresh completed candle")}


def _quieted(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.INFO and "quieted" in r.getMessage()]


def test_binance_451_block_warns_but_never_escalates(monitor, caplog):
    # Owner decision 2026-11-30: the known Binance HTTP 451 geo-block on the
    # direct leg is recorded and counted, never a Sentry error.
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.INFO, logger="parlay_bot.perpetuals.runtime_health"):
        for minutes in (0, 2, 4, 8, 10, 12, 30):
            monitor.publish(BINANCE_BLOCKED, now=t0 + timedelta(minutes=minutes))
    assert _errors(caplog) == []
    assert any("HEALTH ALERT feed:binance:BTC" in r.getMessage() for r in caplog.records
               if r.levelno == logging.WARNING)
    assert len(_quieted(caplog)) == 1
    assert "feed:binance:BTC" in _quieted(caplog)[0]
    assert "failures=63" in _quieted(caplog)[0]


def test_binance_block_siblings_never_attempted_stay_quiet(monitor, caplog):
    # The collector stops after the first blocked asset, so the other
    # assets report "never attempted" for the same venue-wide 451 block.
    faults = {
        "feed:binance:BTC": "source=blocked failures=63 no verified fresh completed candle",
        "feed:binance:XRP": "never attempted",
    }
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.INFO, logger="parlay_bot.perpetuals.runtime_health"):
        for minutes in (0, 10, 12):
            monitor.publish(faults, now=t0 + timedelta(minutes=minutes))
    assert _errors(caplog) == []
    assert len(_quieted(caplog)) == 2


def test_binance_genuine_outage_still_alerts(monitor, caplog):
    # Only the recorded 451 block is quieted; any other binance failure
    # escalates exactly as before.
    fault = {"feed:binance:BTC": (
        "source=network_error failures=3 no verified fresh completed candle")}
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING, logger="parlay_bot.perpetuals.runtime_health"):
        for minutes in (0, 10, 12):
            monitor.publish(fault, now=t0 + timedelta(minutes=minutes))
    assert _errors(caplog) == [(
        "RivaL HEALTH ALERT feed:binance:BTC: source=network_error failures=3 "
        "no verified fresh completed candle (still failing after 10 min)")]


def test_other_venue_block_still_alerts(monitor, caplog):
    # The quieting is Binance-specific: another venue recorded blocked
    # still escalates to an error after the confirm window.
    fault = {"feed:bybit:BTC": (
        "source=blocked failures=9 no verified fresh completed candle")}
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING, logger="parlay_bot.perpetuals.runtime_health"):
        for minutes in (0, 10, 12):
            monitor.publish(fault, now=t0 + timedelta(minutes=minutes))
    assert _errors(caplog) == [(
        "RivaL HEALTH ALERT feed:bybit:BTC: source=blocked failures=9 "
        "no verified fresh completed candle (still failing after 10 min)")]


def test_binance_never_attempted_without_a_block_still_alerts(monitor, caplog):
    # "never attempted" with no blocked sibling in the same pass is not
    # the known 451 block (e.g. the venue was never wired up): it alerts.
    fault = {"feed:binance:BTC": "never attempted"}
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING, logger="parlay_bot.perpetuals.runtime_health"):
        for minutes in (0, 10, 12):
            monitor.publish(fault, now=t0 + timedelta(minutes=minutes))
    assert _errors(caplog) == [(
        "RivaL HEALTH ALERT feed:binance:BTC: never attempted "
        "(still failing after 10 min)")]


def _no_shadows_detail(asset, horizon):
    return (
        f"{asset} {horizon}m has a stored gate-passing XMarket fit and "
        f"180 recent incumbent forecasts but no XMarket shadow rows in "
        "the same completed window; check active model pin, native "
        "source timing and dispersion candles")


XMARKET_NO_SHADOWS = {
    f"xmarket:no_shadows:{asset}:{horizon}": _no_shadows_detail(asset, horizon)
    for asset, horizon in (
        ("BTC", 15), ("BTC", 60), ("SOL", 15), ("XRP", 15), ("XRP", 60))
}


def _incident(monitor, key):
    with monitor.store.connect() as conn:
        return conn.execute(
            "SELECT state,occurrence_count FROM rival_runtime_health_incidents "
            "WHERE issue_key=?", (key,)).fetchone()


def test_xmarket_no_shadows_never_escalates_but_stays_tracked(monitor, caplog):
    # Owner decision 2026-12-01: XMarket shadow issuance is off by the
    # owner's waste-stop order, so no-shadows is the intended state. The
    # incident row keeps tracking (including the resolve/reopen flap and
    # its occurrence count); a Sentry error never fires, and the one
    # counted info line is logged once per boot, not per reopen.
    key = "xmarket:no_shadows:BTC:15"
    fault = {key: XMARKET_NO_SHADOWS[key]}
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.INFO, logger="parlay_bot.perpetuals.runtime_health"):
        monitor.publish(fault, now=t0)
        monitor.publish(fault, now=t0 + timedelta(minutes=2))   # still open
        row = _incident(monitor, key)
        assert (row["state"], row["occurrence_count"]) == ("OPEN", 1)
        monitor.publish({}, now=t0 + timedelta(minutes=4))      # clears
        assert _incident(monitor, key)["state"] == "RESOLVED"
        monitor.publish(fault, now=t0 + timedelta(minutes=6))   # reopen flap
        row = _incident(monitor, key)
        assert (row["state"], row["occurrence_count"]) == ("OPEN", 2)
    assert _errors(caplog) == []
    quieted = [m for m in _quieted(caplog) if key in m]
    assert len(quieted) == 1
    assert "180 recent incumbent forecasts" in quieted[0]


def test_xmarket_no_shadows_all_scopes_quieted(monitor, caplog):
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.INFO, logger="parlay_bot.perpetuals.runtime_health"):
        monitor.publish(XMARKET_NO_SHADOWS, now=t0)
        monitor.publish(XMARKET_NO_SHADOWS, now=t0 + timedelta(minutes=2))
    assert _errors(caplog) == []
    assert len(_quieted(caplog)) == 5
    for key in XMARKET_NO_SHADOWS:
        assert _incident(monitor, key)["state"] == "OPEN"


def test_xmarket_quieting_does_not_leak_to_other_faults(monitor, caplog):
    # Only the no-shadows scopes are quieted: a different fault in the
    # same publish still escalates to an error at once, exactly as before.
    faults = {**XMARKET_NO_SHADOWS,
              "learning_stalled": "last completed cycle 20m ago"}
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.INFO, logger="parlay_bot.perpetuals.runtime_health"):
        monitor.publish(faults, now=t0)
    assert _errors(caplog) == [
        "RivaL HEALTH ALERT learning_stalled: last completed cycle 20m ago"]
    assert len(_quieted(caplog)) == 5



BYBIT_DEAD = {"feed:bybit:XRP": (
    "source=network_error failures=3825 no verified fresh completed candle")}


def test_long_dead_geo_blocked_feed_is_quieted_across_boots(tmp_path, caplog):
    # Scan 73: the bybit/binance incidents have been open since
    # 2026-12-02 (both direct legs are geo-blocked and the relay route
    # is owner-deferred), but escalation state is per-process, so
    # every restart re-fired all eight as fresh Sentry errors. A new
    # outage still escalates on day one; a later boot, with the same
    # incident a day+ old, quiets it to one info line.
    store = SQLiteHotStore(tmp_path / "alerts.sqlite")
    try:
        first = RuntimeHealthMonitor(store)
        t0 = first.started_at + timedelta(minutes=30)
        with caplog.at_level(logging.INFO,
                             logger="parlay_bot.perpetuals.runtime_health"):
            first.publish(BYBIT_DEAD, now=t0)
            first.publish(BYBIT_DEAD, now=t0 + timedelta(minutes=10))
        assert len(_errors(caplog)) == 1  # day one: a real outage alerts
        caplog.clear()
        second = RuntimeHealthMonitor(store)
        t1 = t0 + timedelta(days=14)
        with caplog.at_level(logging.INFO,
                             logger="parlay_bot.perpetuals.runtime_health"):
            second.publish(BYBIT_DEAD, now=t1)
            second.publish(BYBIT_DEAD, now=t1 + timedelta(minutes=10))
        assert _errors(caplog) == []
        assert len(_quieted(caplog)) == 1
        assert "feed:bybit:XRP" in _quieted(caplog)[0]
        assert "open since" in _quieted(caplog)[0]
    finally:
        store.close()


def test_fresh_bybit_network_failure_still_escalates(monitor, caplog):
    # Only the long-dead leg is quieted: a bybit network failure that
    # opened minutes ago escalates exactly as before.
    fault = {"feed:bybit:BTC": (
        "source=network_error failures=3 no verified fresh completed candle")}
    t0 = monitor.started_at + timedelta(minutes=30)
    with caplog.at_level(logging.WARNING,
                         logger="parlay_bot.perpetuals.runtime_health"):
        monitor.publish(fault, now=t0)
        assert _errors(caplog) == []
        monitor.publish(fault, now=t0 + timedelta(minutes=10))
    assert len(_errors(caplog)) == 1


def test_long_open_bybit_failure_with_another_shape_still_escalates(
        tmp_path, caplog):
    # The quieting is shape-gated as well as age-gated: a bybit feed
    # failing for a different reason (invalid data, not the geo-block's
    # network shape) escalates even when the incident is weeks old.
    fault = {"feed:bybit:ETH": (
        "source=invalid_data failures=9 no verified fresh completed candle")}
    store = SQLiteHotStore(tmp_path / "alerts.sqlite")
    try:
        first = RuntimeHealthMonitor(store)
        t0 = first.started_at + timedelta(minutes=30)
        first.publish(fault, now=t0)
        second = RuntimeHealthMonitor(store)
        with caplog.at_level(logging.WARNING,
                             logger="parlay_bot.perpetuals.runtime_health"):
            second.publish(fault, now=t0 + timedelta(days=14))
        assert len(_errors(caplog)) == 1
        assert _quieted(caplog) == []
    finally:
        store.close()
