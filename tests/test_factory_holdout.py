"""Locked holdout proof (FACTORY-SPEC step 5).

An artifact trained on holdout-window data is rejected by the
provenance check; the confirmation tool refuses a second access for
the same family; a passing confirmation writes holdout_access: 1 plus
the paired gain.
"""
from __future__ import annotations

import json

import pytest

from parlay_bot.research import factory_holdout
from tools.factory_holdout_confirm import main as confirm_main


def test_manifest_loads_with_sequestered_window():
    manifest = factory_holdout.load_manifest()
    assert len(manifest.windows) == 1
    window = manifest.windows[0]
    assert (window.end - window.start).days == 27  # 28 calendar days inclusive
    assert len(window.frame_index_sha256) == 64


def test_training_window_intersecting_holdout_is_rejected():
    manifest = factory_holdout.load_manifest()
    with pytest.raises(factory_holdout.HoldoutError, match="intersects locked holdout"):
        factory_holdout.assert_no_overlap(manifest, "2026-11-10T00:00:00Z",
                                          "2026-11-20T00:00:00Z")
    # A clean window passes.
    factory_holdout.assert_no_overlap(manifest, "2026-09-01T00:00:00Z",
                                      "2026-10-01T00:00:00Z")


def test_artifact_provenance_check_rejects_holdout_trained_doc():
    doc = {"provenance": {"training_window": {"start": "2026-11-01T00:00:00Z",
                                              "end": "2026-11-29T00:00:00Z"}}}
    with pytest.raises(factory_holdout.HoldoutError):
        factory_holdout.check_artifact_provenance(doc)
    clean = {"provenance": {"training_window": {"start": "2026-08-01T00:00:00Z",
                                                "end": "2026-10-01T00:00:00Z"}}}
    factory_holdout.check_artifact_provenance(clean)
    with pytest.raises(factory_holdout.HoldoutError, match="does not state"):
        factory_holdout.check_artifact_provenance({"provenance": {}})


def test_confirmation_spends_access_once(tmp_path):
    log = tmp_path / "access.jsonl"
    provenance = factory_holdout.confirm(
        log, family="factory_m3_btc_leads_alts_v1", paired_gain_after_costs=0.004)
    assert provenance["holdout_access"] == 1 and provenance["holdout_passed"] is True
    assert provenance["holdout_paired_gain_after_costs"] == pytest.approx(0.004)
    with pytest.raises(factory_holdout.HoldoutError, match="already accessed"):
        factory_holdout.confirm(log, family="factory_m3_btc_leads_alts_v1",
                                paired_gain_after_costs=0.9)
    # A different family still has its one access.
    other = factory_holdout.confirm(log, family="factory_m7_vol_compression_v1",
                                    paired_gain_after_costs=-0.002)
    assert other["holdout_passed"] is False


def test_confirm_tool_cli(tmp_path, capsys):
    results = tmp_path / "results.json"
    results.write_text(json.dumps({"paired_gain_after_costs": 0.003}))
    log = tmp_path / "access.jsonl"
    assert confirm_main(["--family", "fam_a", "--results", str(results),
                         "--access-log", str(log)]) == 0
    printed = json.loads(capsys.readouterr().out.strip())
    assert printed["holdout_access"] == 1 and printed["family"] == "fam_a"
    assert confirm_main(["--family", "fam_a", "--results", str(results),
                         "--access-log", str(log)]) == 2
