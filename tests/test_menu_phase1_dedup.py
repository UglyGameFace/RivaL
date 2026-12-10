"""Menu untangle Phase 1: every fact has ONE canonical rendering home.

Renders every Bot Performance surface from one fixture and proves the
duplicated blocks of the old menu appear exactly once across all of
them: the live trial table + proving tier
(Models), the contest table (Polymarket), the workbench takeaway
(Models description). Full evidence keeps only what the section views
do not carry — the stopped trial record and the full workbench detail.
"""
from __future__ import annotations

from parlay_bot.discord_app import home as home_module
from parlay_bot.discord_app.performance_panels import build
from parlay_bot.discord_app.trial_board import TrialRow
from tests.test_performance_panels import _xmarket
from tests.test_performance_three_embeds import NOW, _reports

_WORKBENCH = {"candidates": [{
    "candidate_id": "cand-1", "display": "Cand One",
    "status": "NOT_MEASURABLE", "verdict": None, "screen": "G-C",
    "graded_rows": 100, "calls": 90, "progress": "calls 90/100",
    "floors": {"calls": {"have": 90, "need": 100}},
    "blocker_short": "accruing toward its floors",
}]}


def _fixture():
    reports = {**_reports(), "xmarket": _xmarket(), "workbench": _WORKBENCH}
    stopped = TrialRow(name="Stopped one", days=2, results=90, gain=-.001,
                       ahead=0, exchanges=1, stopped=0, passed=False,
                       after_fees_bps=None, family="stopped_family",
                       calls=90, right=40)
    trials = dict(reports["trials"])
    trials["all_rows"] = [*trials["rows"], stopped]
    reports["trials"] = trials
    return reports


def _surfaces():
    reports = _fixture()
    out = {}
    for section in ("overview", "models", "polymarket", "accuracy", "health"):
        embeds = build("BTC", 5, reports, section=section, now=NOW,
                       venues=("hyperliquid",))
        out[section] = "\n".join(str(e.to_dict()) for e in embeds)
    return out


def test_xmarket_block_renders_nowhere():
    # Owner-approved removal (2026-12-09): the XMarket display left
    # every Performance surface; the lane ended in November.
    surfaces = _surfaces()
    for section, text in surfaces.items():
        assert "Qualified imports are on" not in text, section
        assert "XMarket activity" not in text, section
        assert "XMarket lifecycle" not in text, section


def test_stopped_record_omits_the_xmarket_row():
    # The xmarket_v1 stopped row leaves Models with the rest of the
    # XMarket display; other stopped rows stay listed.
    reports = _fixture()
    dead = TrialRow(name="XMarket", days=10, results=522, gain=-.002,
                    ahead=0, exchanges=1, stopped=0, passed=False,
                    after_fees_bps=None, family="xmarket_v1",
                    calls=0, right=0)
    trials = dict(reports["trials"])
    trials["all_rows"] = [*trials["all_rows"], dead]
    reports["trials"] = trials
    embeds = build("BTC", 5, reports, section="models", now=NOW,
                   venues=("hyperliquid",))
    text = "\n".join(str(e.to_dict()) for e in embeds)
    assert "Stopped trial record" in text and "Stopped one" in text
    assert "XMarket" not in text


def test_trial_table_and_proving_render_on_models_only():
    surfaces = _surfaces()
    for section, text in surfaces.items():
        if section == "models":
            assert "🧪 Test models here (8)" in text
            assert "🔬 PROVING — not qualified" in text
        else:
            assert "🧪 Test models here (8)" not in text, section
            assert "🔬 PROVING — not qualified" not in text, section


def test_contest_table_renders_on_polymarket_only():
    surfaces = _surfaces()
    for section, text in surfaces.items():
        if section == "polymarket":
            assert "Polymarket contest" in text
            assert "Pooled 5ee9" in text
        else:
            assert "Pooled 5ee9" not in text, section


def test_stopped_record_renders_on_models_only():
    # Phase 3: the stopped record's one home is the Models view —
    # Full evidence (its Phase 1 home) is cut.
    surfaces = _surfaces()
    for section, text in surfaces.items():
        if section == "models":
            assert "🧪 Stopped trial record" in text
            assert "Stopped one" in text
        else:
            assert "Stopped one" not in text, section


def test_takeaway_renders_once_on_the_models_board():
    surfaces = _surfaces()
    # The WORKBENCH takeaway ("No model has qualified yet…") renders
    # once, at the top of the Models board. (The Polymarket view has
    # its own, different contest takeaway — a different fact.)
    assert surfaces["models"].count("No model has qualified yet") == 1
    for section in ("overview", "polymarket", "accuracy", "health"):
        assert "No model has qualified yet" not in surfaces[section], section
    # Neither workbench rendering carries it any more.
    assert "Takeaway" not in home_module.workbench_text(_WORKBENCH)
    assert "Takeaway" not in home_module.workbench_text(_WORKBENCH, full=True)
    # The full workbench detail itself lives on the Models view.
    assert "Cand One" in surfaces["models"]


def test_learning_explainer_is_not_a_test_models_landing_field():
    from parlay_bot.discord_app.research_dashboard import _FIELD_GROUPS

    assert "How is RivaL learning?" not in _FIELD_GROUPS["accuracy"]["better"]
    # Its one home remains: the lineage detail topic still exists.
    from parlay_bot.discord_app.research_dashboard import ACCURACY_DETAIL_LABELS

    assert ACCURACY_DETAIL_LABELS["lineage"] == "How is RivaL learning?"
