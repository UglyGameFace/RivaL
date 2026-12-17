"""Venue-paused stand-down for the stock discovery missing alert.

Measured (probe FIX-REPORT-2-SPX-SPY, through 2026-12-16):
Polymarket stopped publishing the SPX/SPY Daily Up/Down pair after
2026-12-10 -- series 10383 / 11303 top out at 2026-12-10, no
replacement exists, and the pair stayed dark on 2026-12-15/16 while
the other seven Daily Up/Down names published. The missing alert
fired correctly on 2026-12-11/14/15; after that the continued
absence is a known venue pause, and the ERROR (36 counts in one 6h
problem-log window on 2026-12-16/17) is pure noise.

The stand-down lives in ``VENUE_PAUSED_SERIES``: an entry matches
only while the series' latest publication is still the entry's
evidence date and the stand-down date has been reached. These tests
pin both directions: the paused pair goes quiet (INFO) on/after
2026-12-16, it still alerted before that date, a publication newer
than the evidence date voids the entry (alerting resumes), and a
genuinely missing ACTIVE family still raises the ERROR.
"""
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from parlay_bot.perpetuals.stock_thresholds import (
    POLY_DUD_SERIES,
    VENUE_PAUSED_SERIES,
    StockThresholdsRecorder,
    venue_paused_entry,
)
from parlay_bot.storage.hot import SQLiteHotStore

PROBE = (Path(__file__).resolve().parents[2]
         / "rival-stock-prediction-probe-20261201")
FIX = PROBE / "fix-20261211"
requires_fix = pytest.mark.skipif(
    not FIX.is_dir(), reason="2026-12-11 fix fixtures not present")

LOGGER = "parlay_bot.perpetuals.stock_thresholds"
DEC17 = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)  # Wed 10:00 ET


def _event(day: date) -> dict:
    return {"endDate": f"{day.isoformat()}T21:00:00Z"}


def _alert(caplog, *, family, underlying, day, series_events):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        StockThresholdsRecorder._discovery_alert(
            family=family, underlying=underlying, day=day,
            via_slug=False, via_series=False, via_listing=False,
            series_events=series_events, degraded=False)
    return [r for r in caplog.records]


# -- the registry itself ------------------------------------------------------


def test_registry_entries_name_real_dud_series():
    dud = {(s.underlying) for s in POLY_DUD_SERIES}
    assert {(e.family, e.underlying) for e in VENUE_PAUSED_SERIES} == \
        {("dud", "SPX"), ("dud", "SPY")}
    for entry in VENUE_PAUSED_SERIES:
        assert entry.underlying in dud
        assert entry.last_published == date(2026, 12, 10)
        assert entry.stand_down_from > entry.last_published


def test_entry_matching_is_evidence_bound():
    dec10 = date(2026, 12, 10)
    # Still dark at the evidence date, stand-down reached: matches.
    assert venue_paused_entry(
        "dud", "SPX", prior=dec10, day=date(2026, 12, 17)) is not None
    # Before the stand-down date the pause was not yet confirmed.
    assert venue_paused_entry(
        "dud", "SPX", prior=dec10, day=date(2026, 12, 15)) is None
    # A newer publication voids the entry (the venue resumed).
    assert venue_paused_entry(
        "dud", "SPX", prior=date(2026, 12, 16),
        day=date(2026, 12, 17)) is None
    # Family and underlying are both scoped: the SPY closes-above
    # ladder (resumed under series 13301) is not stood down, and
    # neither is an active single name.
    assert venue_paused_entry(
        "closes_above", "SPY", prior=dec10,
        day=date(2026, 12, 17)) is None
    assert venue_paused_entry(
        "dud", "NVDA", prior=dec10, day=date(2026, 12, 17)) is None
    assert venue_paused_entry(
        "dud", "SPX", prior=None, day=date(2026, 12, 17)) is None


# -- alert behaviour, both directions -----------------------------------------


def test_paused_pair_is_info_not_error_after_stand_down(caplog):
    for underlying in ("SPX", "SPY"):
        records = _alert(
            caplog, family="dud", underlying=underlying,
            day=date(2026, 12, 17),
            series_events=[_event(date(2026, 12, 10))])
        assert not [r for r in records if r.levelno >= logging.WARNING]
        infos = [r.getMessage() for r in records
                 if r.levelno == logging.INFO]
        assert any("known-paused" in m and f"underlying={underlying}" in m
                   and "2026-12-10" in m for m in infos)
        caplog.clear()


def test_paused_pair_still_alerted_before_the_stand_down(caplog):
    """The 2026-12-11/14/15 alerts were correct: a fresh multi-day
    absence alarms before the pause is a confirmed known state."""
    for day in (date(2026, 12, 11), date(2026, 12, 14),
                date(2026, 12, 15)):
        records = _alert(
            caplog, family="dud", underlying="SPX", day=day,
            series_events=[_event(date(2026, 12, 10))])
        errors = [r.getMessage() for r in records
                  if r.levelno == logging.ERROR]
        assert any("discovery missing" in m and "underlying=SPX" in m
                   for m in errors), day
        caplog.clear()


def test_a_newer_publication_restores_the_error(caplog):
    """Auto-resume: the venue publishes again (2026-12-16) and then
    goes dark -- the entry no longer matches, so the missing alert
    fires exactly like for any active series."""
    records = _alert(
        caplog, family="dud", underlying="SPY",
        day=date(2026, 12, 17),
        series_events=[_event(date(2026, 12, 10)),
                       _event(date(2026, 12, 16))])
    errors = [r.getMessage() for r in records
              if r.levelno == logging.ERROR]
    assert any("discovery missing" in m and "underlying=SPY" in m
               and "2026-12-16" in m for m in errors)
    assert not any("known-paused" in r.getMessage() for r in records)


def test_genuinely_missing_active_family_still_alerts(caplog):
    """The stand-down must not loosen any real alert: an active
    single name dark today, and the SPY closes-above ladder dark
    today, both still raise the ERROR."""
    records = _alert(
        caplog, family="dud", underlying="NVDA",
        day=date(2026, 12, 17),
        series_events=[_event(date(2026, 12, 16))])
    assert any("discovery missing" in r.getMessage()
               and "underlying=NVDA" in r.getMessage()
               for r in records if r.levelno == logging.ERROR)
    caplog.clear()
    records = _alert(
        caplog, family="closes_above", underlying="SPY",
        day=date(2026, 12, 17),
        series_events=[_event(date(2026, 12, 16))])
    assert any("discovery missing" in r.getMessage()
               and "family=closes_above" in r.getMessage()
               for r in records if r.levelno == logging.ERROR)


# -- capture-level: the 2026-12-17 shape --------------------------------------


def _fix(name):
    return json.loads((FIX / name).read_text())


@requires_fix
async def test_dec17_capture_stands_the_paused_pair_down(tmp_path, caplog):
    """Replay of the live shape: the SPX/SPY series listings still
    top out at 2026-12-10, everything else is empty -- zero ERRORs,
    one known-paused INFO per paused underlying."""

    def handler(request):
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json={})
        params = request.url.params
        fixture = {
            "10383": "gamma_events_series_10383_window_dec1-11.json",
            "11303": "gamma_events_series_11303_window_dec1-11.json",
        }.get(params.get("series_id", ""))
        return httpx.Response(200, json=_fix(fixture) if fixture else [])

    recorder = StockThresholdsRecorder(
        SQLiteHotStore(tmp_path / "stock.sqlite"))
    with caplog.at_level(logging.INFO, logger=LOGGER):
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as client:
            receipt = await recorder.capture_polymarket(client, now=DEC17)
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
    infos = [r.getMessage() for r in caplog.records
             if r.levelno == logging.INFO]
    for underlying in ("SPX", "SPY"):
        assert any("known-paused" in m and f"underlying={underlying}" in m
                   for m in infos)
    assert receipt["spx-up-or-down-on-december-17-2026"]["rows"] == 0
    assert receipt["spy-up-or-down-on-december-17-2026"]["rows"] == 0
