"""The proving tier: live challengers shown as PROVING — not qualified,
with their prospective record as progress toward the unchanged floors."""
from __future__ import annotations

from parlay_bot.discord_app import trial_board
from parlay_bot.discord_app.trial_board import TrialRow, proving_table


def _row(**overrides):
    base = {"name": "Trend learn", "days": 12, "results": 87, "gain": .003,
            "ahead": 1, "exchanges": 1, "stopped": 0, "passed": False,
            "after_fees_bps": None, "family": "regime_live_v1"}
    base.update(overrides)
    return TrialRow(**base)


def _sections(rows, *, full=False, **board_extra):
    from parlay_bot.discord_app.home import _trials_sections

    board = {"rows": rows, "all_rows": rows, "trials": len(rows), "passed": 0,
             "trials_all": len(rows), "passed_all": 0, "stops": 0,
             "venues": ["okx"], "partial": False, "cut_here": 0,
             "stopped_here": 0}
    board.update(board_extra)
    return _trials_sections({"trials": board}, full=full)


def test_proving_table_shows_floor_progress_for_a_mid_accrual_family():
    text = proving_table([_row()])
    assert "Res/150" in text                      # the outcomes floor, in the header
    assert "87/150" in text                       # graded results so far
    assert "12/21" in text                        # days so far, of the 21-day floor
    assert "+3.0" in text                         # paired edge over the main model
    lines = text.strip("`\n").splitlines()
    assert max(len(line) for line in lines) <= trial_board.PHONE_WIDTH


def test_proving_table_never_prints_an_edge_on_few_results():
    text = proving_table([_row(name="Fast trend", days=3, results=10, gain=.0447,
                               family="regime_live_fast_v1")])
    assert "few" in text                          # under 20 results: no number
    assert "+44.7" not in text
    assert "10/150" in text and "3/21" in text    # progress still shows


def test_proving_table_leaves_out_qualified_rows():
    qualified = _row(name="Trend-only", days=25, results=400, passed=True,
                     family="regime_v1")
    assert proving_table([qualified]) == ""       # qualified is not proving
    text = proving_table([qualified, _row()])
    assert "Trend learn" in text and "Trend-only" not in text


def test_proving_table_fits_a_phone_at_extremes():
    text = proving_table([_row(name="Order-flow-12", days=140,
                               results=12_345_678, gain=-.9999)])
    lines = text.strip("`\n").splitlines()
    assert max(len(line) for line in lines) <= trial_board.PHONE_WIDTH
    assert "12M/150" in text and "99/21" in text


def test_proving_section_states_the_bar_and_the_live_record():
    section = _sections([_row()])
    proving = section["proving"]
    assert "PROVING — not qualified" in proving
    assert "150+ graded outcomes" in proving
    assert "21+ days" in proving
    assert "80%+ quote coverage" in proving
    assert "after-cost" in proving
    assert "87/150" in proving and "12/21" in proving


def test_proving_section_reads_live_rows_even_on_the_full_page():
    """Full evidence lists frozen records too; the proving tier must read
    the live set only, or a stopped family would pose as still proving."""
    frozen = _row(name="Naive Bayes", days=20, results=4938, gain=-.006,
                  family="gaussian_nb_v1")
    section = _sections([_row()], full=True, all_rows=[_row(), frozen])
    assert "Trend learn" in section["proving"]
    assert "Naive Bayes" not in section["proving"]


def test_proving_section_paused_when_records_exist_but_nothing_is_live():
    section = _sections([], full=True, all_rows=[_row()], trials_all=1)
    assert section["table"] == ""
    assert "paused" in section["proving"]
    assert "PROVING — not qualified" in section["proving"]


def test_proving_section_empty_board_says_nothing_is_proving():
    section = _sections([])
    assert "nothing is proving" in section["proving"]


def test_proving_section_says_couldnt_load_when_the_read_failed():
    from parlay_bot.discord_app.home import _trials_sections

    section = _trials_sections({"trials": {"unavailable": True}})
    assert "Couldn't load" in section["proving"]
    assert section["count"] is None


def test_withdrawn_and_unsettled_rows_never_count_as_graded(tmp_path, monkeypatch):
    """The proving record's graded counts come through the canonical
    filter: a row counts only when it settled with a 0/1 outcome. A
    withdrawn row (settled, outcome NULL — the no-trade windows) and an
    unsettled row must never inflate a family's graded calls."""
    import json
    from datetime import UTC, datetime, timedelta

    from parlay_bot.perpetuals import forward_audit
    from parlay_bot.perpetuals.family_governance import FAMILY_PROMOTION_SCHEMA
    from parlay_bot.perpetuals.model_competition import ShadowModelCompetition
    from parlay_bot.storage.hot import SQLiteHotStore

    monkeypatch.setattr(forward_audit, "ISSUE_REGIME_V1_CHALLENGERS", True)
    # Machinery test: the board's graded-count filter, exercised
    # through regime_v1 rows. The 2026-12-12 board retirement of that
    # family is lifted here; it has its own tests
    # (tests/test_dead_family_retirement.py).
    monkeypatch.setattr(trial_board, "_promotion_retired", lambda family: False)
    now = datetime.now(UTC)
    store = SQLiteHotStore(tmp_path / "proving.sqlite")
    try:
        ShadowModelCompetition(store).initialize()
        with store.connect() as conn:
            conn.executescript(FAMILY_PROMOTION_SCHEMA)
            conn.execute(
                """INSERT INTO rival_family_promotion (venue,contract,quote,asset,
                     horizon_minutes,evaluated_at,selected_family,status,reason,evidence_json)
                   VALUES ('okx','BTC-okx','USDT','BTC',5,?,NULL,'held','t',?)""",
                (now.isoformat(), json.dumps(
                    {"regime_v1": {"days": 12, "targets": 300,
                                   "forward_gain": .003}})))

            def forecast(i, *, settled_at, outcome):
                issued = now - timedelta(hours=1, seconds=i)
                conn.execute(
                    """INSERT INTO rival_model_shadow_forecasts (venue,contract,quote,asset,
                         horizon_minutes,family,reference_opened_at,issued_at,target_opened_at,
                         probability_up,incumbent_up,baseline_up,training_count,
                         training_sha256,settled_at,outcome_up,model_brier,incumbent_brier,
                         baseline_brier) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("okx", "BTC-okx", "USDT", "BTC", 5, "regime_v1",
                     issued.isoformat(), issued.isoformat(), issued.isoformat(),
                     .6, .5, .5, 0, "s" * 64,
                     settled_at.isoformat() if settled_at else None, outcome,
                     .2, .25, .25))

            for i in range(25):                    # graded: settled, 0/1 outcome
                forecast(i, settled_at=now, outcome=1 if i < 15 else 0)
            for i in range(10):                    # withdrawn: settled, no outcome
                forecast(100 + i, settled_at=now, outcome=None)
            for i in range(10):                    # not settled yet
                forecast(200 + i, settled_at=None, outcome=None)
        board = trial_board.read(store, asset="BTC", horizon=5, now=now)
        row = board["rows"][0]
        assert (row.family, row.calls, row.right) == ("regime_v1", 25, 15)
        section = _sections(board["rows"])
        assert "300/150" in section["proving"]    # evidence targets, as recorded
    finally:
        store.close()
