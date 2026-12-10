"""Replay workbench date stamps (audit M5): every standings row carries
its evaluated_at date, the summary names the newest grade date, and at
scale the killed record degrades to a dated count instead of being
silently trimmed out of the field."""
from __future__ import annotations

from parlay_bot.discord_app.home import workbench_text


def _cand(cid, display, *, status="EVALUATED", verdict=None, stamp="2026-11-20T16:52:00Z",
          **extra):
    cand = {"candidate_id": cid, "display": display, "status": status,
            "verdict": verdict, "graded_rows": 100, "calls": 90, "days": 3,
            "evaluated_at": stamp}
    cand.update(extra)
    return cand


def test_compact_rows_carry_their_grade_date():
    record = {"candidates": [
        _cand("a", "Cand A", status="NOT_MEASURABLE"),
        _cand("b", "Cand B", verdict="PASS", stamp="2026-12-09T01:38:00Z"),
    ]}
    text = workbench_text(record)
    assert "Cand A — ⏳ not measurable yet · 100 graded · 90 calls (graded 2026-11-20)" in text
    assert "Cand B — ✅ PASSED the screen · 100 graded · 90 calls (graded 2026-12-09)" in text
    assert "Latest graded 2026-12-09." in text


def test_full_view_killed_names_line_kept_when_it_fits():
    record = {"candidates": [
        _cand("a", "Book model · all book signals", verdict="KILL", days=14),
    ]}
    full = workbench_text(record, full=True)
    assert "Killed: Book model · all book signals (" in full
    assert "graded 2026-11-20" in full
    assert len(full) <= 1024


def test_full_view_killed_record_survives_at_scale_as_dated_count():
    killed = [_cand(f"k{i}", f"Killed candidate number {i} with a long name",
                    verdict="KILL", stamp="2026-12-08T20:16:43Z")
              for i in range(30)]
    record = {"candidates": killed}
    full = workbench_text(record, full=True)
    assert len(full) <= 1024
    assert "Killed: 30 candidates · latest graded 2026-12-08" in full
    assert "Grading page" in full
