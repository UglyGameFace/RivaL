"""Per-slot tournament Phase 3 — the live tournament per scope:
slot state seeded on the incumbent, the frozen bar judged per
scope on the paired prospective record (a challenger takes only
the scope it earned; a failed money / halves / CI / calibration
leg blocks the takeover), the kill rule, a former holder winning
its scope back, decay demotion, the empty slot and its restore,
and per-scope isolation throughout (no pooled judgement exists).
"""
import json
from datetime import UTC, datetime, timedelta

from parlay_bot.perpetuals.polymarket_tournament import (
    INCUMBENT_ENGINE_ID,
    PolymarketTournamentRecorder,
    scope_key,
)
from parlay_bot.perpetuals.polymarket_tournament_slots import (
    ScopeTournament,
    judge_pairing,
)
from parlay_bot.storage.hot import SQLiteHotStore

BASE_ENGINE = "trigger-base"
EARLY60 = "trigger-early60"
ALL_SCOPES = [scope_key(asset, horizon)
              for asset in ("BTC", "ETH", "SOL", "XRP")
              for horizon in (5, 15, 60)]


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "t3.sqlite")
    PolymarketTournamentRecorder(store).initialize()
    slots = ScopeTournament(store)
    slots.initialize()
    return store, slots


def _seed(store, *, scope, engine, window_start, net, direction="UP",
          outcome="UP", probability_up=None, market_probability_up=None):
    asset, _, horizon = scope.partition(":")
    slug = f"{asset.lower()}-updown-{'1h' if horizon == '60' else horizon + 'm'}-{window_start}"
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_tournament_rows
               (engine_id, scope_key, asset, horizon, slug,
                condition_id, window_start, decided_at, state,
                state_detail, direction, entry_price, probability_up,
                market_probability_up, call_issued_at, outcome, fee,
                net, grading_basis, source_ref, evidence_sha256,
                evidence_json, projected_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(engine_id, slug) DO NOTHING""",
            (engine, scope, asset, int(horizon), slug,
             f"cond-{slug}", int(window_start),
             datetime.fromtimestamp(window_start + 60, UTC).isoformat(),
             "fired", None, direction, 0.75, probability_up,
             market_probability_up,
             datetime.fromtimestamp(window_start + 60, UTC).isoformat(),
             outcome, 0.0, net, "call", "test_seed", "ab" * 32, "{}",
             datetime.fromtimestamp(window_start + 60, UTC).isoformat()),
        )


def _paired_block(store, *, scope, first_engine, first_net,
                  second_engine, second_net, epoch, days=7, per_day=25,
                  day_offset=0, probabilities=None):
    """Seed the same windows for two engines in one scope: both
    fired and settled, constant nets — a paired record."""
    for day in range(days):
        for j in range(per_day):
            ws = epoch + (day_offset + day) * 86400 + j * 300
            for engine, net in ((first_engine, first_net),
                                (second_engine, second_net)):
                probability = market = None
                if probabilities and engine in probabilities:
                    probability, market = probabilities[engine]
                _seed(store, scope=scope, engine=engine,
                      window_start=ws, net=net,
                      probability_up=probability,
                      market_probability_up=market)


def _slot_log(store):
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT scope_key, kind, from_holder, to_holder,
                      evidence_json
               FROM rival_poly_tournament_slot_log ORDER BY id""",
        ).fetchall()
    return [dict(row) for row in rows]


def test_incumbent_holds_every_scope_at_open(tmp_path):
    store, slots = _store(tmp_path)
    states = slots.slot_states()
    assert sorted(states) == sorted(ALL_SCOPES)
    for state in states.values():
        assert state["holder"] == INCUMBENT_ENGINE_ID
        assert state["empty"] is False
    assert _slot_log(store) == []
    results = slots.evaluate_once()
    assert sorted(results) == sorted(ALL_SCOPES)
    for result in results.values():
        assert result["transition"] is None
        assert result["holder_after"] == INCUMBENT_ENGINE_ID
    assert _slot_log(store) == []
    summary = slots.summary()
    assert summary["epoch_window_start"] == slots.epoch_window_start()
    for block in summary["scopes"].values():
        assert block["holder"] == INCUMBENT_ENGINE_ID
        assert block["last_evaluated_at"] is not None


def test_challenger_takes_only_the_scope_it_earned(tmp_path):
    store, slots = _store(tmp_path)
    epoch = slots.epoch_window_start()
    # BTC:5 — trigger-base earns it outright: +10c against the
    # incumbent's -2c on the same 175 windows over 7 days.
    _paired_block(store, scope="BTC:5", first_engine=BASE_ENGINE,
                  first_net=0.10, second_engine=INCUMBENT_ENGINE_ID,
                  second_net=-0.02, epoch=epoch)
    # ETH:5 — the same challenger is merely fine on the shared
    # windows (+3c against the incumbent's +1c): after the
    # 2026-12-30 reconciliation the money leg passes (positive
    # money is the gate; +5c is only a 'strong' label). But the
    # incumbent's FULL record in this scope is far stronger —
    # 100 solo windows at +10c the challenger never contested —
    # so the full-period leg keeps the scope with the incumbent.
    _paired_block(store, scope="ETH:5", first_engine=BASE_ENGINE,
                  first_net=0.03, second_engine=INCUMBENT_ENGINE_ID,
                  second_net=0.01, epoch=epoch)
    for j in range(100):
        _seed(store, scope="ETH:5", engine=INCUMBENT_ENGINE_ID,
              window_start=epoch + 7 * 86400 + j * 300, net=0.10)
    results = slots.evaluate_once()
    assert results["BTC:5"]["transition"] == "promotion"
    assert results["BTC:5"]["holder_after"] == BASE_ENGINE
    assert results["ETH:5"]["transition"] is None
    assert results["ETH:5"]["holder_after"] == INCUMBENT_ENGINE_ID
    verdict = results["ETH:5"]["verdicts"][BASE_ENGINE]
    assert verdict["passes"] is False
    assert verdict["legs"]["money_bar"] is True
    assert verdict["legs"]["full_period_money"] is False
    assert slots.current_holder("BTC:5") == BASE_ENGINE
    assert slots.current_holder("ETH:5") == INCUMBENT_ENGINE_ID
    for scope in ALL_SCOPES:
        if scope not in ("BTC:5", "ETH:5"):
            assert slots.current_holder(scope) == INCUMBENT_ENGINE_ID
    log = _slot_log(store)
    assert len(log) == 1
    assert log[0]["scope_key"] == "BTC:5"
    assert log[0]["kind"] == "promotion"
    assert log[0]["from_holder"] == INCUMBENT_ENGINE_ID
    assert log[0]["to_holder"] == BASE_ENGINE
    evidence = json.loads(log[0]["evidence_json"])
    assert evidence["paired_settled"] == 175
    assert evidence["legs"]["money_bar"]["pass"] is True
    assert evidence["legs"]["calibration_not_trailing"]["status"] \
        == "not_applicable"
    # The read model names the holder's own call — and never
    # substitutes another engine's row for a scope it didn't win.
    window = epoch + 300
    call = slots.live_call("BTC:5", window)
    assert call["state"] == "call" and call["engine"] == BASE_ENGINE
    other = slots.live_call("ETH:5", window)
    assert other["state"] == "call"
    assert other["engine"] == INCUMBENT_ENGINE_ID


def test_failed_legs_block_the_takeover(tmp_path):
    # Money leg (reconciled 2026-12-30 with the owner's
    # 2026-12-24 amendment): the gate is POSITIVE paired money;
    # +5c/call is a 'strong' label on the leg, never a gate. A
    # negative mean never takes a scope, however clean the rest
    # of the record.
    paired = [{
        "window_start": 1_800_000_000 + (i // 25) * 86400 + (i % 25) * 300,
        "challenger_net": -0.03, "holder_net": -0.05,
        "direction": "UP", "outcome": "UP",
        "probability_up": None, "market_probability_up": None,
    } for i in range(175)]
    verdict = judge_pairing(paired)
    assert verdict["passes"] is False
    assert verdict["legs"]["money_bar"]["pass"] is False
    assert verdict["legs"]["money_bar"]["strong"] is False
    assert verdict["legs"]["beats_holder"]["pass"] is True
    assert verdict["legs"]["paired_difference_ci"]["pass"] is True
    # A +3c mean passes the money gate and is NOT labelled
    # strong; a +8c mean carries the strong label. (The
    # pre-reconciliation rule failed the +3c record on this
    # leg alone — the outside diagnosis's +2.80c case.)
    for mean, strong in ((0.03, False), (0.08, True)):
        paired = [{
            "window_start": 1_800_000_000 + (i // 25) * 86400
            + (i % 25) * 300,
            "challenger_net": mean, "holder_net": -0.05,
            "direction": "UP", "outcome": "UP",
            "probability_up": None, "market_probability_up": None,
        } for i in range(175)]
        verdict = judge_pairing(paired)
        assert verdict["legs"]["money_bar"]["pass"] is True
        assert verdict["legs"]["money_bar"]["strong"] is strong
    # Halves leg: a record that lost its first half has not
    # passed, even at a strong overall mean.
    paired = [{
        "window_start": 1_800_000_000 + (i // 25) * 86400 + (i % 25) * 300,
        "challenger_net": -0.05 if i < 87 else 0.25,
        "holder_net": -0.30,
        "direction": "UP", "outcome": "UP",
        "probability_up": None, "market_probability_up": None,
    } for i in range(175)]
    verdict = judge_pairing(paired)
    assert verdict["passes"] is False
    assert verdict["legs"]["both_halves_positive"]["pass"] is False
    assert verdict["legs"]["money_bar"]["pass"] is True
    # CI leg: a positive average difference whose day-clustered
    # interval crosses zero has not passed.
    paired = [{
        "window_start": 1_800_000_000 + day * 86400 + j * 300,
        "challenger_net": 1.10 if day == 0 else 0.02,
        "holder_net": 0.10 if day == 0 else 0.12,
        "direction": "UP", "outcome": "UP",
        "probability_up": None, "market_probability_up": None,
    } for day in range(2) for j in range(88)]
    verdict = judge_pairing(paired)
    assert verdict["passes"] is False
    assert verdict["legs"]["paired_difference_ci"]["pass"] is False
    # Calibration leg: an engine whose stated probabilities trail
    # the market's on its own paired rows has not passed, and a
    # thin probability sample is unproven, not applicable-free.
    paired = [{
        "window_start": 1_800_000_000 + (i // 25) * 86400 + (i % 25) * 300,
        "challenger_net": 0.10, "holder_net": 0.0,
        "direction": "UP", "outcome": "DOWN",
        "probability_up": 0.99, "market_probability_up": 0.90,
    } for i in range(175)]
    verdict = judge_pairing(paired)
    assert verdict["passes"] is False
    leg = verdict["legs"]["calibration_not_trailing"]
    assert leg["status"] == "judged" and leg["pass"] is False
    assert leg["challenger_brier"] > leg["market_brier"]
    for row in paired[10:]:
        row["probability_up"] = None
    verdict = judge_pairing(paired)
    leg = verdict["legs"]["calibration_not_trailing"]
    assert leg["status"] == "unproven" and leg["pass"] is False
    assert verdict["passes"] is False


def test_full_period_money_leg_blocks_a_paired_only_winner():
    # The 2026-12-30 diagnosis scenario, in miniature: the
    # challenger beats the holder on every shared window (350
    # paired, +$30.78 vs +$20.33) but its solo calls lose
    # enough that over the full period it made only +$0.87
    # against the holder's +$20.33. Paired-only ranking
    # promoted it; the full-period leg must not.
    paired = [{
        "window_start": 1_800_000_000 + (i // 25) * 86400
        + (i % 25) * 300,
        "challenger_net": 30.78 / 350, "holder_net": 20.33 / 350,
        "direction": "UP", "outcome": "UP",
        "probability_up": None, "market_probability_up": None,
    } for i in range(350)]
    verdict = judge_pairing(paired, full={
        "challenger_total": 0.87, "holder_total": 20.33,
        "challenger_settled": 392, "holder_settled": 350})
    assert verdict["legs"]["beats_holder"]["pass"] is True
    assert verdict["legs"]["full_period_money"]["pass"] is False
    assert verdict["passes"] is False
    # The same paired record with a full record that also
    # wins takes the scope (every other leg already passes
    # on this construction).
    verdict = judge_pairing(paired, full={
        "challenger_total": 25.00, "holder_total": 20.33,
        "challenger_settled": 392, "holder_settled": 350})
    assert verdict["legs"]["full_period_money"]["pass"] is True
    assert verdict["passes"] is True
    # Without full-period data the leg reports itself
    # not-applicable rather than inventing a judgement.
    verdict = judge_pairing(paired)
    leg = verdict["legs"]["full_period_money"]
    assert leg["status"] == "not_applicable" and leg["pass"] is True


def test_killed_challenger_stops_being_judged(tmp_path):
    store, slots = _store(tmp_path)
    epoch = slots.epoch_window_start()
    scope = "SOL:15"
    # A paired record that would pass on its own...
    _paired_block(store, scope=scope, first_engine=EARLY60,
                  first_net=0.10, second_engine=INCUMBENT_ENGINE_ID,
                  second_net=0.01, epoch=epoch)
    # ...buried under the challenger's own deeper losses on
    # windows the incumbent never contested: its own record is
    # negative past the floor, so it is killed for the scope and
    # the passing paired record is never judged.
    for j in range(120):
        ws = epoch + 40 * 86400 + j * 300
        _seed(store, scope=scope, engine=EARLY60, window_start=ws,
              net=-0.30)
    results = slots.evaluate_once()
    assert slots.engine_status(scope, EARLY60) == "killed"
    assert results[scope]["holder_after"] == INCUMBENT_ENGINE_ID
    assert results[scope]["transition"] is None
    assert EARLY60 not in results[scope]["verdicts"]
    assert _slot_log(store) == []
    # No un-kill: more strong paired windows change nothing.
    _paired_block(store, scope=scope, first_engine=EARLY60,
                  first_net=0.10, second_engine=INCUMBENT_ENGINE_ID,
                  second_net=0.01, epoch=epoch, day_offset=80)
    results = slots.evaluate_once()
    assert slots.engine_status(scope, EARLY60) == "killed"
    assert results[scope]["holder_after"] == INCUMBENT_ENGINE_ID


def test_former_holder_wins_the_scope_back(tmp_path):
    store, slots = _store(tmp_path)
    epoch = slots.epoch_window_start()
    scope = "BTC:15"
    probabilities = {INCUMBENT_ENGINE_ID: (0.85, 0.75)}
    # Phase A: trigger-base takes the scope — +6c against the
    # incumbent's honest +4c on the same windows.
    _paired_block(store, scope=scope, first_engine=BASE_ENGINE,
                  first_net=0.06, second_engine=INCUMBENT_ENGINE_ID,
                  second_net=0.04, epoch=epoch, days=7, per_day=22,
                  probabilities=probabilities)
    results = slots.evaluate_once()
    assert results[scope]["holder_after"] == BASE_ENGINE
    # Phase B: the incumbent runs away with the next stretch
    # (+20c against +1c) and wins its scope back by the same bar
    # on the cumulative paired record.
    _paired_block(store, scope=scope, first_engine=BASE_ENGINE,
                  first_net=0.01, second_engine=INCUMBENT_ENGINE_ID,
                  second_net=0.20, epoch=epoch, days=7, per_day=22,
                  day_offset=7, probabilities=probabilities)
    results = slots.evaluate_once()
    assert results[scope]["transition"] == "promotion"
    assert results[scope]["holder_after"] == INCUMBENT_ENGINE_ID
    verdict = results[scope]["verdicts"][INCUMBENT_ENGINE_ID]
    assert verdict["passes"] is True
    assert verdict["legs"]["calibration_not_trailing"] is True
    log = _slot_log(store)
    assert [(row["kind"], row["from_holder"], row["to_holder"])
            for row in log] == [
        ("promotion", INCUMBENT_ENGINE_ID, BASE_ENGINE),
        ("promotion", BASE_ENGINE, INCUMBENT_ENGINE_ID),
    ]


def test_challenger_holder_decays_out(tmp_path):
    store, slots = _store(tmp_path)
    epoch = slots.epoch_window_start()
    scope = "XRP:60"
    _paired_block(store, scope=scope, first_engine=BASE_ENGINE,
                  first_net=0.08, second_engine=INCUMBENT_ENGINE_ID,
                  second_net=0.02, epoch=epoch, days=7, per_day=22)
    results = slots.evaluate_once()
    assert results[scope]["holder_after"] == BASE_ENGINE
    # The holder's own next 100 graded calls run below
    # break-even (windows the incumbent never contested, so no
    # promotion can fire): decay demotes it, slot to incumbent.
    for j in range(100):
        ws = epoch + 30 * 86400 + j * 300
        _seed(store, scope=scope, engine=BASE_ENGINE,
              window_start=ws, net=-0.05)
    results = slots.evaluate_once()
    assert results[scope]["transition"] == "demotion_decay"
    assert results[scope]["holder_after"] == INCUMBENT_ENGINE_ID
    log = _slot_log(store)
    assert [row["kind"] for row in log] == [
        "promotion", "demotion_decay"]


def test_empty_slot_is_honest_and_restores(tmp_path):
    store, slots = _store(tmp_path)
    epoch = slots.epoch_window_start()
    scope = "SOL:5"
    # The incumbent decays below break-even on its trailing 100
    # with no challenger able to take the scope: the slot goes
    # empty rather than falling back to an unproven call.
    for day in range(7):
        for j in range(25):
            ws = epoch + day * 86400 + j * 300
            _seed(store, scope=scope, engine=INCUMBENT_ENGINE_ID,
                  window_start=ws, net=-0.04)
    results = slots.evaluate_once()
    assert results[scope]["transition"] == "slot_emptied"
    assert results[scope]["holder_after"] is None
    state = slots.slot_state(scope)
    assert state["empty"] is True and state["holder"] is None
    call = slots.live_call(scope, epoch + 300)
    assert call["state"] == "empty_slot" and call["call"] is None
    # A fresh trailing 100 at a profit restores the incumbent.
    for j in range(100):
        ws = epoch + 30 * 86400 + j * 300
        _seed(store, scope=scope, engine=INCUMBENT_ENGINE_ID,
              window_start=ws, net=0.10)
    results = slots.evaluate_once()
    assert results[scope]["transition"] == "slot_restored"
    assert results[scope]["holder_after"] == INCUMBENT_ENGINE_ID
    log = _slot_log(store)
    assert [row["kind"] for row in log] == [
        "slot_emptied", "slot_restored"]


def test_evaluation_stamps_freshness_per_scope(tmp_path):
    _unused_store, slots = _store(tmp_path)
    first = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    slots.evaluate_once(now=first)
    for state in slots.slot_states().values():
        assert state["last_evaluated_at"] == first.isoformat()
    second = first + timedelta(minutes=10)
    slots.evaluate_once(now=second)
    for state in slots.slot_states().values():
        assert state["last_evaluated_at"] == second.isoformat()
