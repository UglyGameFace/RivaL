"""M6 labelling: when a trial row has a long result record but no calls
graded on the judged exchanges, its Right % renders "—" — the Models
view's Comparison scope note must say why, instead of leaving the dash
to read as missing data. The note appears only when such a row exists."""
from __future__ import annotations

from parlay_bot.discord_app.home import _trials_sections
from parlay_bot.discord_app.trial_board import TrialRow


def _row(**overrides):
    base = {"name": "6-year", "days": 18, "results": 3969, "gain": .0036,
            "ahead": 1, "exchanges": 8, "stopped": 0, "passed": False,
            "after_fees_bps": None, "family": "pooled_15m_1a10acfb6945",
            "calls": 0, "right": 0, "gain_basis": "baseline"}
    base.update(overrides)
    return TrialRow(**base)


def _sections(rows):
    board = {"rows": rows, "all_rows": rows, "trials": len(rows), "passed": 0,
             "trials_all": len(rows), "passed_all": 0, "stops": 0,
             "venues": ["okx"], "partial": False, "cut_here": 0,
             "stopped_here": 0}
    return _trials_sections({"trials": board})


def test_scope_note_explains_dash_for_uncounted_row():
    sections = _sections([_row()])
    assert "shows — for Right %" in sections["how_to_read"]
    assert "judged exchanges" in sections["how_to_read"]


def test_scope_note_absent_when_every_row_has_calls():
    sections = _sections([_row(calls=1200, right=640)])
    assert "shows — for Right %" not in sections["how_to_read"]


def test_scope_note_absent_for_few_results():
    sections = _sections([_row(results=10)])
    assert "shows — for Right %" not in sections["how_to_read"]
