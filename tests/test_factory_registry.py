"""Factory registry loader proof (FACTORY-SPEC step 1).

The registry loads, rejects a KILLED method_id, and rejects a registry
whose active entries exceed the per-lane sweep bound. No behavior
change: nothing consumes the registry yet.
"""
from __future__ import annotations

import pytest

from parlay_bot.research import factory


def _doc(entries: str) -> str:
    return "version: 1\nentries:\n" + entries


def _entry(method_id="M3", family="factory_x_v1", assets="[BTC]",
           horizons="[5]", label="directional", status="active",
           groups="[candle]"):
    return (f"  - method_id: {method_id}\n"
            f"    family: {family}\n"
            f"    feature_groups: {groups}\n"
            f"    model_shape: logistic\n"
            f"    assets: {assets}\n"
            f"    horizons: {horizons}\n"
            f"    label: {label}\n"
            f"    status: {status}\n")


def test_default_registry_loads_with_wave1_active():
    registry = factory.load_registry()
    assert registry.version == 1
    active = registry.active_entries()
    # M3/M7 from step 1; the M2A/M6 daily entries joined in step 7;
    # M8/M9 joined with the perp gap fill (model gaps); M5 joined
    # with the book-depth estate consumer (features, not direction).
    assert {e.method_id for e in active} == {"M3", "M7", "M2A", "M6", "M8", "M9", "M5"}
    daily = [e for e in active if e.label == "daily_cross_section"]
    assert {e.method_id for e in daily} == {"M2A", "M6"}
    assert all(e.horizons == (1440,) for e in daily)
    m3 = registry.entry_for_family("factory_m3_btc_leads_alts_v1")
    assert m3 is not None and m3.assets == ("ETH", "SOL", "XRP")
    m7 = registry.entry_for_family("factory_m7_vol_compression_v1")
    assert m7 is not None and m7.horizons == (5, 15, 60)


def test_registry_rejects_killed_method():
    for killed in sorted(factory.KILLED_METHOD_IDS):
        doc = _doc(_entry(method_id=killed))
        with pytest.raises(factory.RegistryError, match="KILLED"):
            factory.validate_registry(factory.parse_registry_text(doc))


def test_registry_rejects_lane_over_sweep_bound():
    entries = "".join(
        _entry(family=f"factory_x_{i}_v1") for i in range(factory.MAX_VARIANTS_PER_LANE + 1)
    )
    with pytest.raises(factory.RegistryError, match="sweep bound"):
        factory.validate_registry(factory.parse_registry_text(_doc(entries)))


def test_registry_rejects_unknown_group_and_bad_status():
    with pytest.raises(factory.RegistryError, match="unknown feature groups"):
        factory.validate_registry(factory.parse_registry_text(
            _doc(_entry(groups="[nope]"))))
    with pytest.raises(factory.RegistryError, match="invalid status"):
        factory.validate_registry(factory.parse_registry_text(
            _doc(_entry(status="zombie"))))


def test_v1_groups_off_masks_unkept_groups():
    registry = factory.load_registry()
    m7 = registry.entry_for_family("factory_m7_vol_compression_v1")
    off = m7.v1_groups_off()
    # M7 keeps candle + multi_horizon; the rest of the v1 groups mask out.
    assert "candle" not in off and "multi_horizon" not in off
    assert "premium" in off and "funding" in off and "binance_tape" in off
