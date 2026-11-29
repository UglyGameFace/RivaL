"""Inner-gate numbers must be stored, for fitted and unfitted scopes.

Bucket C audit (2026-11-28, Section 5): the lifecycle tool computed
the (eval_days, eval_targets, fit_rows) triple and stored it nowhere
-- fit_rows was not even emitted. These tests pin the fix: evaluate()
emits the full triple, and a run persists one row per scope for all
12 scopes, including scopes that never fitted.
"""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

from parlay_bot.perpetuals.xmarket_model import (
    XmarketInnerGateLog,
    record_inner_gate_run,
)
from tools import xmarket_unattended_lifecycle as lifecycle


def _sources():
    return {
        "verification": {
            "polymarket": {"status": "verified"},
            "kalshi": {"status": "verified"},
        },
        "receipts": [{"sha256": "a" * 64}],
    }


def _mock_input(monkeypatch, *, sources=None):
    monkeypatch.setattr(lifecycle, "load_frames_manifests",
        lambda *args, **kwargs: ({"verified": object()},
                                  {"provider_sha256_by_month": {"okx:2026-10": "a" * 64}}))

    async def native(_asset):
        return _sources() if sources is None else sources

    monkeypatch.setattr(lifecycle, "_read_originals", native)


def _inner(days=7, *, targets=110, fit_rows=900, measured=True):
    return {"publish_kind": "report", "artifact": None, "report": {
        "training_status": "research_only",
        "outer_validation_test_scored": False,
        "train_only_feature_ablation": {
            "status": "measured_train_only" if measured else "insufficient_train_only_fold",
            "uses_outer_validation_or_test": False, "can_publish_model": False,
            "fold": {"eval_days": days, "eval_targets": targets,
                     "fit_rows": fit_rows},
        },
    }}


def _evaluate(monkeypatch, tmp_path, *, asset="BTC", inner):
    _mock_input(monkeypatch)

    def train(**kwargs):
        if kwargs.get("research_only"):
            return inner
        return {"publish_kind": "report", "artifact": None,
                "report": {"gate_failures": ["validation_brier_gain<=0.005"]}}

    monkeypatch.setattr(lifecycle, "train_run", train)
    return lifecycle.evaluate(
        asset=asset, manifests=tmp_path, as_of=date(2026, 11, 17),
        publish_passing=False,
    )


def test_evaluate_emits_the_exact_triple_it_computed(monkeypatch, tmp_path):
    result = _evaluate(monkeypatch, tmp_path,
                       inner=_inner(days=7, targets=110, fit_rows=900))
    assert len(result["scopes"]) == 3
    for scope in result["scopes"]:
        assert scope["inner_eval_days"] == 7
        assert scope["inner_eval_targets"] == 110
        assert scope["inner_fit_rows"] == 900
        assert scope["inner_gate_passed"] is True


def test_below_gate_triple_is_still_emitted_in_full(monkeypatch, tmp_path):
    result = _evaluate(monkeypatch, tmp_path,
                       inner=_inner(days=3, targets=110, fit_rows=900,
                                    measured=False))
    for scope in result["scopes"]:
        assert scope["inner_eval_days"] == 3
        assert scope["inner_eval_targets"] == 110
        assert scope["inner_fit_rows"] == 900
        assert scope["inner_gate_passed"] is False


def test_source_blocked_scopes_emit_a_null_triple(monkeypatch, tmp_path):
    sources = _sources()
    sources["verification"]["kalshi"]["status"] = "unverified"
    _mock_input(monkeypatch, sources=sources)
    monkeypatch.setattr(lifecycle, "train_run",
                        lambda **kwargs: (_ for _ in ()).throw(
                            AssertionError("unverified native data admitted")))
    result = lifecycle.evaluate(
        asset="BTC", manifests=tmp_path, as_of=date(2026, 11, 17),
        publish_passing=False,
    )
    assert len(result["scopes"]) == 3
    for scope in result["scopes"]:
        assert scope["inner_eval_days"] is None
        assert scope["inner_eval_targets"] is None
        assert scope["inner_fit_rows"] is None
        assert scope["inner_gate_passed"] is False


def _report(asset, scopes):
    return {"asset": asset, "as_of_utc": "2026-11-17", "scopes": scopes}


def _scope(horizon, *, days=None, targets=None, fit_rows=None,
           passed=False, status="awaiting_inner_fold"):
    return {"horizon_minutes": horizon, "status": status,
            "inner_eval_days": days, "inner_eval_targets": targets,
            "inner_fit_rows": fit_rows, "inner_gate_passed": passed}


def test_record_run_stores_all_twelve_scopes(learning_store):
    """One row per scope per run: fitted scopes keep their exact
    triple; the scopes that never fitted still get a row (NULLs)."""
    fitted = [_scope(5, days=9, targets=240, fit_rows=1200, passed=True,
                     status="inner_train_only_ready"),
              _scope(15, days=7, targets=110, fit_rows=900, passed=True,
                     status="offline_gates_failed"),
              _scope(60, days=3, targets=110, fit_rows=900)]
    unfitted = [_scope(5), _scope(15), _scope(60)]
    assert record_inner_gate_run(learning_store, _report("BTC", fitted)) == 3
    for asset in ("ETH", "SOL", "XRP"):
        assert record_inner_gate_run(
            learning_store, _report(asset, unfitted)) == 3
    with learning_store.connect() as conn:
        rows = conn.execute(
            "SELECT asset,horizon_minutes,eval_days,eval_targets,fit_rows,"
            "gates_passed,status,as_of_utc FROM rival_xmarket_inner_gates"
        ).fetchall()
    assert len(rows) == 12
    by_scope = {(r["asset"], r["horizon_minutes"]): r for r in rows}
    btc15 = by_scope[("BTC", 15)]
    assert (btc15["eval_days"], btc15["eval_targets"], btc15["fit_rows"]) == (7, 110, 900)
    assert btc15["gates_passed"] == 1
    assert btc15["status"] == "offline_gates_failed"
    assert btc15["as_of_utc"] == "2026-11-17"
    btc60 = by_scope[("BTC", 60)]
    assert (btc60["eval_days"], btc60["eval_targets"], btc60["fit_rows"]) == (3, 110, 900)
    assert btc60["gates_passed"] == 0
    for asset in ("ETH", "SOL", "XRP"):
        for horizon in (5, 15, 60):
            row = by_scope[(asset, horizon)]
            assert row["eval_days"] is None
            assert row["eval_targets"] is None
            assert row["fit_rows"] is None
            assert row["gates_passed"] == 0


def test_latest_returns_the_newest_run_for_a_scope(learning_store):
    log = XmarketInnerGateLog(learning_store)
    record_inner_gate_run(learning_store, _report("SOL", [
        _scope(15, days=3, targets=110, fit_rows=900)]))
    record_inner_gate_run(learning_store, _report("SOL", [
        _scope(15, days=8, targets=130, fit_rows=950, passed=True,
               status="inner_train_only_ready")]))
    latest = log.latest("SOL", 15)
    assert latest is not None
    assert (latest["eval_days"], latest["eval_targets"],
            latest["fit_rows"]) == (8, 130, 950)
    assert latest["gates_passed"] == 1
    assert log.latest("SOL", 60) is None


def test_fitting_run_persists_its_scopes_end_to_end(monkeypatch, tmp_path,
                                                    learning_store):
    """A mocked fitting run -> record: fitted and below-gate scopes
    alike land in the table with the triple the run computed."""
    result = _evaluate(monkeypatch, tmp_path,
                       inner=_inner(days=7, targets=110, fit_rows=900))
    assert record_inner_gate_run(learning_store, result) == 3
    log = XmarketInnerGateLog(learning_store)
    for horizon in (5, 15, 60):
        row = log.latest("BTC", horizon)
        assert row is not None
        assert (row["eval_days"], row["eval_targets"],
                row["fit_rows"]) == (7, 110, 900)
        assert row["gates_passed"] == 1


def _run_main(monkeypatch, tmp_path, *, result, store):
    monkeypatch.setattr(lifecycle, "evaluate", lambda **kwargs: result)
    if store is None:
        settings = SimpleNamespace(rival_database_url=None)
    else:
        settings = SimpleNamespace(rival_database_url=SimpleNamespace(
            get_secret_value=lambda: "unused-in-test"))
        monkeypatch.setattr(lifecycle, "PostgresHotStore",
                            lambda _url: store)
    monkeypatch.setattr(lifecycle, "Settings", lambda: settings)
    out = tmp_path / "report.json"
    code = lifecycle.main([
        "--asset", "BTC", "--manifests-dir", str(tmp_path),
        "--as-of", "2026-11-17", "--out", str(out),
    ])
    return code, json.loads(out.read_text())


def test_main_records_inner_gates_when_a_database_is_configured(
        monkeypatch, tmp_path, learning_store):
    result = _report("BTC", [_scope(15, days=7, targets=110, fit_rows=900,
                                    passed=True,
                                    status="inner_train_only_ready")])
    code, written = _run_main(monkeypatch, tmp_path, result=result,
                              store=learning_store)
    assert code == 0
    assert written["inner_gates_recorded"] is True
    row = XmarketInnerGateLog(learning_store).latest("BTC", 15)
    assert row is not None
    assert (row["eval_days"], row["eval_targets"], row["fit_rows"]) == (7, 110, 900)


def test_main_without_a_database_reports_not_recorded(
        monkeypatch, tmp_path):
    result = _report("BTC", [_scope(15, days=7, targets=110, fit_rows=900,
                                    passed=True)])
    code, written = _run_main(monkeypatch, tmp_path, result=result,
                              store=None)
    assert code == 0
    assert written["inner_gates_recorded"] is False
