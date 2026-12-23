"""Deployment proof requires the exact renderer and real, complete lifecycle reads."""
from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tools import discloud_performance_panels as probe


def _report():
    return {
        "source_sha256": {"home.py": "a" * 64}, "read_only": True,
        "sends_discord_messages": False, "proves_edge": False,
        "panels": {key: {"embeds": 1, "characters": 1700,
                         "xmarket_absent": True}
                   for key in ("models",)},
        "scopes": [{"asset": a, "horizon_minutes": h, "usable_imports": 1,
                    "issued_24h": 26, "settled_24h": 8, "private_document": "never print"}
                   for a in ("BTC", "ETH", "SOL", "XRP") for h in (5, 15, 60)],
    }


def test_console_result_is_allowlisted_and_cannot_claim_a_deployment_from_stale_source():
    report = _report()
    clean = probe.checked_report(probe.MARKER + json.dumps(report), report["source_sha256"])
    assert "never print" not in json.dumps(clean)
    assert clean["proves_edge"] is False
    assert clean["twap_assets_120s"] is None
    with pytest.raises(ValueError):
        probe.checked_report(probe.MARKER + json.dumps(report), {"home.py": "b" * 64})
    with pytest.raises(ValueError):
        probe.checked_report("no marker", report["source_sha256"])
    with pytest.raises(ValueError):
        probe.checked_report((probe.MARKER + json.dumps(report) + "\n") * 2,
                             report["source_sha256"])


@pytest.mark.parametrize("bad", [True, -1, 5, "private output", 1.0])
def test_twap_count_is_strictly_bounded(bad):
    report = {**_report(), "twap_assets_120s": bad}
    with pytest.raises(ValueError, match="invalid TWAP count"):
        probe.checked_report(probe.MARKER + json.dumps(report), report["source_sha256"])


def test_release_counts_recent_polybolt_assets_only(learning_store):
    from datetime import UTC, datetime, timedelta

    from parlay_bot.perpetuals.settlement_index import IndexTick, SettlementIndexRecorder

    assert probe._recent_twap_assets(learning_store) is None
    recorder = SettlementIndexRecorder(learning_store)
    recorder.initialize()
    assert probe._recent_twap_assets(learning_store) == 0
    now = datetime.now(UTC)
    for venue, asset, age in [("polymarket", "BTC", 30), ("polymarket", "BTC", 5),
                              ("polymarket", "ETH", 1), ("polymarket", "SOL", 130),
                              ("kalshi", "XRP", 5)]:
        stamp = now - timedelta(seconds=age)
        recorder.note(IndexTick(venue, asset, stamp, stamp, 1.0, None, "a" * 64))
        assert recorder.flush() == 1
    report = {**_report(), "twap_assets_120s": probe._recent_twap_assets(learning_store)}
    checked = probe.checked_report(probe.MARKER + json.dumps(report), report["source_sha256"])
    assert checked["twap_assets_120s"] == 2


@pytest.mark.parametrize("problem", ["missing_scope", "xmarket_present", "write"])
def test_incomplete_render_or_mutating_probe_cannot_pass(problem):
    report = copy.deepcopy(_report())
    if problem == "missing_scope":
        report["scopes"].pop()
    elif problem == "xmarket_present":
        report["panels"]["models"]["xmarket_absent"] = False
    else:
        report["read_only"] = False
    with pytest.raises(ValueError):
        probe.checked_report(probe.MARKER + json.dumps(report), report["source_sha256"])


def _embed(description, fields):
    return SimpleNamespace(description=description, fields=[
        SimpleNamespace(name=name, value=value) for name, value in fields])


def test_display_text_excludes_only_the_workbench_field():
    # A graded candidate named "XMarket fit" is grading-record data, not
    # the removed lifecycle display: it must not trip the absence check.
    text = probe._display_text([_embed("Models", [
        ("Replay workbench", "Passed: XMarket fit · BTC 60m."),
        ("Comparison scope", "No scored trial comparisons yet.")])])
    assert "xmarket" not in text.lower()
    # The same word anywhere else in the render still counts as present.
    text = probe._display_text([_embed("Models", [
        ("Replay workbench", "Passed: some other candidate."),
        ("XMarket lifecycle", "imported; waiting for first shadow")])])
    assert "xmarket" in text.lower()
    text = probe._display_text([_embed("XMarket lifecycle", [])])
    assert "xmarket" in text.lower()


def test_checked_report_names_the_in_container_assertion():
    report = _report()
    report["probe_assertion"] = "BTC renderer lifecycle unavailable"
    with pytest.raises(ValueError, match="BTC renderer lifecycle unavailable"):
        probe.checked_report(probe.MARKER + json.dumps(report), report["source_sha256"])
    report["probe_assertion"] = "remote text is never honoured"
    with pytest.raises(ValueError, match="unverified renderer source"):
        probe.checked_report(probe.MARKER + json.dumps(report), report["source_sha256"])


def _fake_console(monkeypatch, stdout):
    import io

    payload = json.dumps({"apps": {"shell": {"stdout": stdout}}}).encode()
    monkeypatch.setattr(probe.request, "urlopen",
                        lambda req, timeout: io.BytesIO(payload))
    monkeypatch.setenv("DISCLOUD_TOKEN", "private-token")
    monkeypatch.setenv("DISCLOUD_APP_ID", "private-app")


def test_main_prints_the_named_assertion_and_nothing_remote(monkeypatch, capsys):
    import hashlib
    from pathlib import Path

    root = Path(probe.__file__).resolve().parents[1]
    expected = {p: hashlib.sha256((root / p).read_bytes()).hexdigest()
                for p in probe.FILES}
    report = {"source_sha256": expected, "read_only": True,
              "sends_discord_messages": False, "proves_edge": False,
              "probe_assertion": "XMarket lifecycle unavailable"}
    _fake_console(monkeypatch, probe.MARKER + json.dumps(report))
    assert probe.main() == 1
    text = capsys.readouterr().out
    assert "XMarket lifecycle unavailable" in text
    assert "private-token" not in text


def test_main_never_prints_unlisted_error_text(monkeypatch, capsys):
    _fake_console(monkeypatch, probe.MARKER + "{broken remote payload")
    assert probe.main() == 1
    text = capsys.readouterr().out
    assert "JSONDecodeError" in text and "broken remote payload" not in text


def test_api_failures_never_echo_secrets_or_remote_stderr(monkeypatch, capsys):
    monkeypatch.setenv("DISCLOUD_TOKEN", "private-token")
    monkeypatch.setenv("DISCLOUD_APP_ID", "private-app")

    def fail(req, timeout):
        assert req.get_method() == "PUT" and req.full_url.endswith("/console")
        raise RuntimeError("private-token postgres://credentials")

    monkeypatch.setattr(probe.request, "urlopen", fail)
    assert probe.main() == 1
    text = capsys.readouterr().out
    assert "RuntimeError" in text and "private-token" not in text and "postgres" not in text


def test_probe_renders_actual_views_through_read_only_connections(learning_store, monkeypatch):
    from parlay_bot import config
    from parlay_bot.storage import hot
    from tests.test_xmarket_status import _setup, _shadow

    _setup(learning_store)
    _shadow(learning_store)
    from parlay_bot.discord_app import xmarket_status

    original_read = xmarket_status.read
    lifecycle_assets = []

    def tracked_read(store, *, asset, now=None):
        lifecycle_assets.append(asset)
        return original_read(store, asset=asset, now=now)

    monkeypatch.setattr(xmarket_status, "read", tracked_read)
    attempts = []

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, params=()):
            attempts.append(sql.strip().split()[0].upper())
            assert attempts[-1] in ("SELECT", "WITH")
            return self.conn.execute(sql, params)

    class ReadOnly:
        def __getattr__(self, name):
            return getattr(learning_store, name)

        @contextmanager
        def connect(self):
            with learning_store.connect() as conn:
                yield Connection(conn)

        def close(self):
            pass

    def connect(_dsn, *, read_only):
        assert read_only is True
        return ReadOnly()

    monkeypatch.setattr(hot, "PostgresHotStore", connect)
    monkeypatch.setattr(config, "Settings", lambda: SimpleNamespace(
        rival_database_url=SimpleNamespace(get_secret_value=lambda: "private-dsn")))
    report = probe.host_report()
    assert set(attempts) <= {"SELECT", "WITH"}
    accepted = probe.checked_report(probe.MARKER + json.dumps(report), report["source_sha256"])
    assert len(accepted["scopes"]) == 12
    assert sorted(lifecycle_assets) == ["BTC", "ETH", "SOL", "XRP"]
    assert all(p["xmarket_absent"] for p in accepted["panels"].values())
