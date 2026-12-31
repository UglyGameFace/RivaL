"""Per-slot tournament Phase 1 — the scope/engine registry and the
unified per-(engine, scope) record: registry shape, projection of
the incumbent / trigger challengers / learner-direction from their
source ledgers, exactly-once + grading fill, per-scope isolation,
and the reconciliation proof against the composed engine's own
summary (the Phase 0 split method)."""
import hashlib
import time
from datetime import UTC, datetime

import pytest

from parlay_bot.perpetuals.model_checkpoints import canonical
from parlay_bot.perpetuals.polymarket_composed import (
    MODEL as INCUMBENT,
)
from parlay_bot.perpetuals.polymarket_composed import (
    PolymarketComposedEngine,
)
from parlay_bot.perpetuals.polymarket_learning import (
    polymarket_fee,
    polymarket_scheduled_fee_rate,
)
from parlay_bot.perpetuals.polymarket_tournament import (
    ENGINES,
    INCUMBENT_ENGINE_ID,
    LEARNER_DIRECTION_ENGINE_ID,
    PolymarketTournamentRecorder,
    learner_direction_state,
    registrations,
    scope_key,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    MODEL as BASE_MODEL,
)
from parlay_bot.perpetuals.polymarket_trigger import (
    PolymarketTriggerChallenger,
)
from parlay_bot.perpetuals.polymarket_trigger_measurement import (
    TriggerLearnerMeasurement,
)
from parlay_bot.storage.hot import SQLiteHotStore

WS = 1_796_184_000
ISSUED = datetime.fromtimestamp(WS + 181, UTC)
EARLY60 = "polymarket-desk-trigger-early60-v1"


def _store(tmp_path):
    store = SQLiteHotStore(tmp_path / "t1.sqlite")
    challenger = PolymarketTriggerChallenger(store)
    challenger.initialize()
    TriggerLearnerMeasurement(store).initialize()
    engine = PolymarketComposedEngine(store)
    engine.initialize()
    tournament = PolymarketTournamentRecorder(store)
    tournament.initialize()
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rival_polymarket_ai_outcomes (
                slug TEXT PRIMARY KEY, condition_id TEXT NOT NULL,
                direction TEXT NOT NULL, resolved_at TEXT NOT NULL,
                observed_at TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
        """)
    return store, challenger, engine, tournament


def _slug(asset="BTC", window=900, start=WS):
    unit = {300: "5m", 900: "15m", 3600: "1h"}[window]
    return f"{asset.lower()}-updown-{unit}-{start}"


def _call(challenger, *, slug=None, direction="Up", entry=0.77,
          up_ask=None, down_ask=None, model=BASE_MODEL, asset="BTC",
          window=900, start=WS):
    slug = slug or _slug(asset, window, start)
    inserted = challenger.record_call(
        slug=slug, condition_id=f"cond-{slug}",
        resolution_source="polymarket", window_start=start,
        issued_at=datetime.fromtimestamp(start + 181, UTC),
        direction=direction, entry_price=entry,
        mid_price=entry - 0.005,
        up_ask=entry if up_ask is None else up_ask,
        down_ask=0.24 if down_ask is None else down_ask,
        displacement=0.001, reference_price=100.0, spot_price=100.1,
        trigger_meta={}, model=model, asset=asset, window_seconds=window)
    assert inserted
    return slug


def _read(store, *, slug, state="ok", learner_direction="UP",
          probability=0.90, trigger_direction="UP", entry=0.77,
          asset="BTC", horizon=15):
    evidence = canonical({"slug": slug, "state": state})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_trigger_learner_reads
               (trigger_model,slug,condition_id,asset,horizon,
                resolution_source,recorded_at,trigger_direction,
                entry_price,learner_model,learner_state,state_detail,
                probability_up,learner_direction,weights_sha256,
                weights_updates,features_json,evidence_sha256,
                evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (BASE_MODEL, slug, f"cond-{slug}", asset, horizon,
             "polymarket", ISSUED.isoformat(), trigger_direction, entry,
             "polymarket-fullcontext-logistic-v1", state,
             None if state == "ok" else "seeded", probability,
             learner_direction, "ab" * 32, 137, None,
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )


def _outcome(store, *, slug, direction):
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_polymarket_ai_outcomes
               (slug,condition_id,direction,resolved_at,observed_at,
                receipt_sha256,receipt_json)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, f"cond-{slug}", direction, ISSUED.isoformat(),
             ISSUED.isoformat(), "cd" * 32, "{}"),
        )


def _rows(store, engine_id=None):
    with store.connect() as conn:
        if engine_id is None:
            return conn.execute(
                "SELECT * FROM rival_poly_tournament_rows").fetchall()
        return conn.execute(
            "SELECT * FROM rival_poly_tournament_rows "
            "WHERE engine_id=?", (engine_id,)).fetchall()


# ---- registry ---------------------------------------------------------


def test_registry_covers_twelve_scopes_with_frozen_roster(tmp_path):
    _store_tuple = _store(tmp_path)
    tournament = _store_tuple[3]
    registry = tournament.registry()
    pairs = {(row["scope_key"], row["engine_id"]) for row in registry}
    assert pairs == {(key, engine.engine_id)
                     for key, engine in registrations()}
    scopes = {key for key, _engine in registrations()}
    assert len(scopes) == 12
    # The incumbent and the learner-direction challenger contest
    # every scope. The window-fitted variants (winfit5 / winfit60)
    # and the disp03 / disp08 / cap80 variants were retired
    # 2026-12-24 (owner kill order, pipes audit): they are absent
    # from VARIANTS, so the registry built from it holds no slot
    # for them in any scope.
    for key in scopes:
        assert (key, INCUMBENT_ENGINE_ID) in pairs
        assert (key, LEARNER_DIRECTION_ENGINE_ID) in pairs
        assert (key, "trigger-base") in pairs
    for retired in ("trigger-winfit5", "trigger-winfit60",
                    "trigger-disp03", "trigger-disp08", "trigger-cap80"):
        assert all(engine_id != retired for _key, engine_id in pairs)
    # No no-band control: no record exists for it in RivaL's
    # ledgers, so it is not registered (the registration rule).
    assert all("noband" not in engine.engine_id for engine in ENGINES)
    roles = {row["engine_id"]: row["role"] for row in registry}
    assert roles[INCUMBENT_ENGINE_ID] == "incumbent"
    assert roles["trigger-base"] == "challenger"
    assert scope_key("BTC", 15) == "BTC:15"


# ---- incumbent projection + reconciliation ----------------------------


def _seed_composed_mix(store, challenger, engine):
    """One scope (BTC:15) with an agree, a veto, a skip and a cold
    decision, composed through the engine's own path."""
    agree = _call(challenger)
    _read(store, slug=agree, probability=0.90)
    assert engine.compose_for_slug(agree) == "agree"
    veto = _call(challenger, slug=_slug(start=WS + 900), start=WS + 900)
    _read(store, slug=veto, learner_direction="DOWN", probability=0.30)
    assert engine.compose_for_slug(veto) == "veto"
    skip = _call(challenger, slug=_slug(start=WS + 1800),
                 start=WS + 1800)
    _read(store, slug=skip, probability=0.62)
    assert engine.compose_for_slug(skip) == "skip"
    cold = _call(challenger, slug=_slug(start=WS + 2700),
                 start=WS + 2700)
    _read(store, slug=cold, state="cold", learner_direction=None,
          probability=None)
    assert engine.compose_for_slug(cold) == "cold"
    return {"agree": agree, "veto": veto, "skip": skip, "cold": cold}


def test_incumbent_projection_matches_composed_summary(tmp_path):
    store, challenger, engine, tournament = _store(tmp_path)
    slugs = _seed_composed_mix(store, challenger, engine)
    for slug in slugs.values():
        _outcome(store, slug=slug, direction="UP")
    counts = tournament.record_pending()
    assert counts["incumbent"] == 4
    rows = {row["slug"]: row for row in _rows(store, INCUMBENT_ENGINE_ID)}
    assert rows[slugs["agree"]]["state"] == "fired"
    assert rows[slugs["agree"]]["grading_basis"] == "call"
    assert rows[slugs["veto"]]["state"] == "vetoed"
    assert rows[slugs["veto"]]["grading_basis"] == "would_have_been"
    assert rows[slugs["skip"]]["state"] == "skipped"
    assert rows[slugs["skip"]]["grading_basis"] == "would_have_been"
    cold_row = rows[slugs["cold"]]
    assert cold_row["state"] == "no_fire"
    assert cold_row["state_detail"] == "cold"
    assert cold_row["grading_basis"] == "none"
    # A no-fire row takes the outcome stamp but never a grade.
    assert cold_row["outcome"] == "UP"
    assert cold_row["net"] is None
    # The unified record equals the engine's own summary, per scope.
    summary = engine.summary()
    block = summary["by_scope"]["BTC:15"]
    mine = tournament.scope_summary("BTC:15", INCUMBENT_ENGINE_ID)
    assert mine["fired_graded"] == block["agreed_graded"] == 1
    assert mine["fired_mean_net_cents"] == pytest.approx(
        block["agreed_after_fee_mean_net_cents"])
    assert mine["vetoed"]["graded"] == block["vetoed_graded"] == 1
    assert mine["vetoed"]["mean_net_cents"] == pytest.approx(
        block["vetoed_would_be_after_fee_mean_net_cents"])
    assert mine["skipped"]["graded"] == block["skipped_graded"] == 1
    assert mine["skipped"]["mean_net_cents"] == pytest.approx(
        block["skipped_would_be_after_fee_mean_net_cents"])
    # And the formal reconciliation against the Phase 0 method.
    verdict = tournament.reconcile_incumbent()
    assert verdict["all_match"], verdict


def test_incumbent_capped_decision_projects_as_refusal(tmp_path):
    store, challenger, _engine, tournament = _store(tmp_path)
    slug = _call(challenger, entry=0.80)
    evidence = canonical({"slug": slug, "decision": "capped"})
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_composed_decisions
               (model,trigger_model,slug,condition_id,asset,horizon,
                resolution_source,decided_at,read_recorded_at,
                trigger_direction,entry_price,learner_model,
                learner_state,state_detail,probability_up,
                learner_direction,weights_sha256,weights_updates,
                decision,evidence_sha256,evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (INCUMBENT, BASE_MODEL, slug, f"cond-{slug}", "BTC", 15,
             "polymarket", ISSUED.isoformat(), ISSUED.isoformat(),
             "UP", 0.80, "polymarket-fullcontext-logistic-v1", "ok",
             None, 0.93, "UP", "ab" * 32, 137, "capped",
             hashlib.sha256(evidence.encode()).hexdigest(), evidence),
        )
    _outcome(store, slug=slug, direction="UP")
    tournament.record_pending()
    row = _rows(store, INCUMBENT_ENGINE_ID)[0]
    assert row["state"] == "capped"
    assert row["grading_basis"] == "would_have_been"
    rate = polymarket_scheduled_fee_rate(
        asset="BTC", horizon=15, issued_at=ISSUED)
    expected = 1.0 - 0.80 - polymarket_fee(0.80, rate)
    assert row["net"] == pytest.approx(expected)
    assert tournament.reconcile_incumbent()["all_match"]


# ---- trigger challenger projection ------------------------------------


def test_trigger_challenger_fired_and_terminal_no_fire(tmp_path):
    store, challenger, _engine, tournament = _store(tmp_path)
    fired = _call(challenger, model=EARLY60, asset="ETH", window=300,
                  entry=0.71, up_ask=0.71, down_ask=0.30)
    quiet = _slug("ETH", 300, WS + 300)
    challenger.record_rejection(
        slug=quiet, window_start=WS + 300,
        recorded_at=datetime.fromtimestamp(WS + 600, UTC),
        direction="Up",
        reject_reason="no_trigger: trigger conditions never met",
        mid_price=None, trigger_meta={}, model=EARLY60)
    rejected = _slug("ETH", 300, WS + 600)
    challenger.record_rejection(
        slug=rejected, window_start=WS + 600,
        recorded_at=datetime.fromtimestamp(WS + 700, UTC),
        direction="Down", reject_reason="coin_flip: no edge",
        mid_price=0.50, trigger_meta={}, model=EARLY60)
    _outcome(store, slug=fired, direction="UP")
    counts = tournament.record_pending()
    assert counts["trigger_fired"] == 1
    assert counts["trigger_no_fire"] == 2
    rows = {row["slug"]: row
            for row in _rows(store, "trigger-early60")}
    fired_row = rows[fired]
    assert fired_row["scope_key"] == "ETH:5"
    assert fired_row["state"] == "fired"
    assert fired_row["grading_basis"] == "call"
    assert fired_row["probability_up"] is None
    assert fired_row["market_probability_up"] == pytest.approx(
        0.71 / (0.71 + 0.30))
    rate = polymarket_scheduled_fee_rate(
        asset="ETH", horizon=5, issued_at=ISSUED)
    assert fired_row["net"] == pytest.approx(
        1.0 - 0.71 - polymarket_fee(0.71, rate))
    assert rows[quiet]["state"] == "no_fire"
    assert rows[quiet]["state_detail"] == "no_trigger"
    assert rows[quiet]["direction"] == "UP"
    assert rows[rejected]["state"] == "no_fire"
    assert rows[rejected]["state_detail"] == "triggered_but_rejected"
    assert rows[rejected]["direction"] == "DOWN"


def test_trigger_challenger_over_cap_projects_as_capped(tmp_path):
    # The outside diagnosis's research-variant item (2026-12-30):
    # a raw trigger call entered above the live $0.75 cap used
    # to project as a fire, while the cap-enabled incumbent and
    # the learner-direction challenger record the same entry as
    # a capped refusal. The cap now binds the trigger variants
    # identically: over-cap projects capped / would-have-been,
    # at-cap still projects fired.
    store, challenger, _engine, tournament = _store(tmp_path)
    over = _call(challenger, model=EARLY60, asset="ETH", window=300,
                 entry=0.82, up_ask=0.82, down_ask=0.19)
    at_cap = _call(challenger, model=EARLY60, asset="ETH", window=300,
                   start=WS + 300, entry=0.75, up_ask=0.75,
                   down_ask=0.26)
    _outcome(store, slug=over, direction="UP")
    _outcome(store, slug=at_cap, direction="UP")
    tournament.record_pending()
    rows = {row["slug"]: row
            for row in _rows(store, "trigger-early60")}
    over_row = rows[over]
    assert over_row["state"] == "capped"
    assert over_row["grading_basis"] == "would_have_been"
    rate = polymarket_scheduled_fee_rate(
        asset="ETH", horizon=5, issued_at=ISSUED)
    assert over_row["net"] == pytest.approx(
        1.0 - 0.82 - polymarket_fee(0.82, rate))
    cap_row = rows[at_cap]
    assert cap_row["state"] == "fired"
    assert cap_row["grading_basis"] == "call"


def test_directionless_no_fire_row_still_takes_the_outcome(tmp_path):
    _unused, challenger, _engine, tournament = _store(tmp_path)
    start = int(time.time()) - 10_000
    slug = _slug("ETH", 300, start)
    challenger.record_rejection(
        slug=slug, window_start=start,
        recorded_at=datetime.fromtimestamp(start + 100, UTC),
        direction=None, reject_reason="no_trigger_mid_out_of_band",
        mid_price=0.5, trigger_meta={})
    _outcome(_unused, slug=slug, direction="DOWN")
    counts = tournament.record_pending()
    assert counts["trigger_no_fire"] == 1
    summary = tournament.scope_summary("ETH:5", "trigger-base")
    assert summary["by_state"]["no_fire"] == 1
    with _unused.connect() as conn:
        row = conn.execute(
            "SELECT outcome, net FROM rival_poly_tournament_rows "
            "WHERE engine_id='trigger-base' AND slug=?",
            (slug,)).fetchone()
    assert row["outcome"] == "DOWN"
    assert row["net"] is None


def test_no_fire_waits_for_window_close(tmp_path):
    _unused, challenger, _engine, tournament = _store(tmp_path)
    start = int(time.time()) - 100
    slug = _slug("BTC", 300, start)
    challenger.record_rejection(
        slug=slug, window_start=start,
        recorded_at=datetime.fromtimestamp(start + 100, UTC),
        direction="Up",
        reject_reason="no_trigger: trigger conditions never met",
        mid_price=None, trigger_meta={}, model=EARLY60)
    counts = tournament.record_pending(now=start + 100)
    assert counts["trigger_no_fire"] == 0
    counts = tournament.record_pending(now=start + 300 + 301)
    assert counts["trigger_no_fire"] == 1


# ---- learner-direction -------------------------------------------------


def test_learner_direction_state_rule():
    # In band, at or under the cap: fires.
    assert learner_direction_state(
        horizon=15, learner_state="ok", learner_direction="UP",
        entry_price=0.72)[0] == "fired"
    # Above the cap: a capped refusal, graded would-have-been.
    state, basis, _ = learner_direction_state(
        horizon=15, learner_state="ok", learner_direction="UP",
        entry_price=0.80)
    assert (state, basis) == ("capped", "would_have_been")
    # Below the band floor on 5m/15m: no fire.
    assert learner_direction_state(
        horizon=5, learner_state="ok", learner_direction="DOWN",
        entry_price=0.65)[0] == "no_fire"
    # 60m is cap-only: no floor, but the cap and the band top bind.
    assert learner_direction_state(
        horizon=60, learner_state="ok", learner_direction="UP",
        entry_price=0.65)[0] == "fired"
    assert learner_direction_state(
        horizon=60, learner_state="ok", learner_direction="UP",
        entry_price=0.95)[0] == "no_fire"
    assert learner_direction_state(
        horizon=60, learner_state="ok", learner_direction="UP",
        entry_price=0.88)[0] == "capped"
    # A cold or unreadable learner gives the engine no direction.
    assert learner_direction_state(
        horizon=15, learner_state="cold", learner_direction=None,
        entry_price=None)[0] == "no_fire"
    assert learner_direction_state(
        horizon=15, learner_state="missing_features",
        learner_direction=None, entry_price=None)[2] == \
        "missing_features"


def test_learner_direction_projection_uses_the_reads_direction(tmp_path):
    store, challenger, _engine, tournament = _store(tmp_path)
    # The trigger proposed UP; the learner says UP too, at a side
    # ask inside the band: the learner-direction engine fires UP
    # at the UP ask, with the read's own probability.
    slug = _call(challenger, entry=0.72, up_ask=0.72, down_ask=0.30)
    _read(store, slug=slug, learner_direction="UP", probability=0.74)
    # The learner disagrees with the next proposal: it takes its
    # OWN side (DOWN at the DOWN ask) — never the trigger's side.
    slug2 = _call(challenger, slug=_slug(start=WS + 900),
                  start=WS + 900, entry=0.30, up_ask=0.72,
                  down_ask=0.30)
    _read(store, slug=slug2, learner_direction="DOWN",
          probability=0.28, trigger_direction="UP", entry=0.30)
    _outcome(store, slug=slug, direction="UP")
    _outcome(store, slug=slug2, direction="DOWN")
    tournament.record_pending()
    rows = {row["slug"]: row
            for row in _rows(store, LEARNER_DIRECTION_ENGINE_ID)}
    first = rows[slug]
    assert first["state"] == "fired"
    assert first["direction"] == "UP"
    assert first["entry_price"] == pytest.approx(0.72)
    assert first["probability_up"] == pytest.approx(0.74)
    second = rows[slug2]
    # DOWN ask 0.30 is below the band floor: no fire, but the row
    # records the direction the engine would have taken.
    assert second["state"] == "no_fire"
    assert second["state_detail"] == "band"
    assert second["direction"] == "DOWN"
    assert second["entry_price"] == pytest.approx(0.30)


# ---- exactly-once, grading fill, isolation -----------------------------


def test_projection_is_exactly_once_and_grades_late(tmp_path):
    store, challenger, engine, tournament = _store(tmp_path)
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.90)
    assert engine.compose_for_slug(slug) == "agree"
    first = tournament.record_pending()
    assert first["incumbent"] == 1
    row = _rows(store, INCUMBENT_ENGINE_ID)[0]
    assert row["outcome"] is None and row["net"] is None
    second = tournament.record_pending()
    assert second["projected"] == 0 and second["graded"] == 0
    _outcome(store, slug=slug, direction="UP")
    third = tournament.record_pending()
    assert third["projected"] == 0 and third["graded"] >= 1
    row = _rows(store, INCUMBENT_ENGINE_ID)[0]
    assert row["outcome"] == "UP"
    assert row["net"] is not None
    assert len(_rows(store)) == len(_rows(store, INCUMBENT_ENGINE_ID)) \
        + len(_rows(store, "trigger-base")) \
        + len(_rows(store, LEARNER_DIRECTION_ENGINE_ID))


def test_scope_summaries_never_pool(tmp_path):
    store, challenger, engine, tournament = _store(tmp_path)
    btc = _call(challenger)
    _read(store, slug=btc, probability=0.90)
    assert engine.compose_for_slug(btc) == "agree"
    eth = _call(challenger, slug=_slug("ETH", 900, WS + 900),
                asset="ETH", start=WS + 900)
    _read(store, slug=eth, probability=0.90, asset="ETH")
    assert engine.compose_for_slug(eth) == "agree"
    _outcome(store, slug=btc, direction="UP")
    _outcome(store, slug=eth, direction="DOWN")
    tournament.record_pending()
    btc_summary = tournament.scope_summary("BTC:15", INCUMBENT_ENGINE_ID)
    eth_summary = tournament.scope_summary("ETH:15", INCUMBENT_ENGINE_ID)
    assert btc_summary["rows"] == 1 and btc_summary["fired_wins"] == 1
    assert eth_summary["rows"] == 1 and eth_summary["fired_wins"] == 0
    assert btc_summary["fired_mean_net_cents"] > 0
    assert eth_summary["fired_mean_net_cents"] < 0
    # There is no pooled read on the recorder: every summary takes
    # a scope, and an unknown scope reads as its own empty record.
    assert not hasattr(tournament, "summary")
    empty = tournament.scope_summary("SOL:60", INCUMBENT_ENGINE_ID)
    assert empty["rows"] == 0


# ---- batched writes (2026-12-19 cleanup) -------------------------------


class _CountingConn:
    """Connection proxy counting INSERT/UPDATE statements against
    the tournament rows table — the repro instrument for the
    connection-held defect (one statement per row before the fix)."""

    def __init__(self, inner, counter):
        self._inner = inner
        self._counter = counter

    def execute(self, sql, params=()):
        head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if head in ("INSERT", "UPDATE") \
                and "rival_poly_tournament_rows" in sql:
            self._counter[head] = self._counter.get(head, 0) + 1
        return self._inner.execute(sql, params)

    def executescript(self, script):
        return self._inner.executescript(script)

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _counting(store):
    counter: dict = {}
    real_connect = store.connect
    store.connect = lambda *a, **k: _CountingConn(
        real_connect(*a, **k), counter)
    return counter, real_connect


def test_projection_writes_in_batches_not_per_row(tmp_path):
    store, challenger, _engine, tournament = _store(tmp_path)
    n = 300
    for i in range(n):
        _call(challenger, slug=_slug(start=WS + i * 900),
              start=WS + i * 900)
    counter, real_connect = _counting(store)
    try:
        counts = tournament.record_pending()
    finally:
        store.connect = real_connect
    assert counts["trigger_fired"] == n
    # 300 rows through the 40-row insert chunk = 8 statements for
    # the base engine (plus the learner-direction pass over the
    # same calls, also chunked) — never one statement per row.
    assert 0 < counter["INSERT"] <= 2 * -(-n // 40)
    assert len(_rows(store, "trigger-base")) == n


def test_grading_writes_in_batches_not_per_row(tmp_path):
    store, challenger, _engine, tournament = _store(tmp_path)
    n = 250
    for i in range(n):
        _call(challenger, slug=_slug(start=WS + i * 900),
              start=WS + i * 900)
    tournament.record_pending()
    for i in range(n):
        _outcome(store, slug=_slug(start=WS + i * 900), direction="UP")
    counter, real_connect = _counting(store)
    try:
        counts = {"graded": 0}
        tournament._grade_pending(counts, n)
    finally:
        store.connect = real_connect
    # Only the trigger-base rows carry a 'call' grade in this seed
    # (the incumbent/learner passes projected none — no reads), so
    # the graded set is exactly the base rows; allow the full
    # pending set as the bound either way.
    assert counts["graded"] >= n
    assert 0 < counter["UPDATE"] <= -(-counts["graded"] // 100) + 1
    graded = [row for row in _rows(store, "trigger-base")
              if row["outcome"] == "UP"]
    assert len(graded) == n
    assert all(row["net"] is not None for row in graded)


def test_grading_update_casts_float_case_arms(tmp_path):
    """Regression for the 2026-12-19 production failure: on Postgres
    an untyped parameter inside CASE resolves the CASE to text, and
    assigning it to the DOUBLE PRECISION fee/net columns raised
    DatatypeMismatch on every tournament sweep (SQLite never raises
    it, so the batching tests above could not see it). The grading
    UPDATE must CAST its fee/net THEN arms; the text outcome arm
    stays plain."""
    store, challenger, _engine, tournament = _store(tmp_path)
    _call(challenger, slug=_slug(start=WS), start=WS)
    tournament.record_pending()
    _outcome(store, slug=_slug(start=WS), direction="UP")
    statements: list = []

    class _CapturingConn(_CountingConn):
        def execute(self, sql, params=()):
            if sql.lstrip().upper().startswith("UPDATE") \
                    and "rival_poly_tournament_rows" in sql:
                statements.append(sql)
            return super().execute(sql, params)

    real_connect = store.connect
    store.connect = lambda *a, **k: _CapturingConn(
        real_connect(*a, **k), {})
    try:
        counts = {"graded": 0}
        tournament._grade_pending(counts, 10)
    finally:
        store.connect = real_connect
    assert counts["graded"] == 1
    assert statements, "grading wrote no UPDATE"
    sql = statements[0]
    assert "fee = CASE id WHEN ? THEN CAST(? AS DOUBLE PRECISION)" in sql
    assert "net = CASE id WHEN ? THEN CAST(? AS DOUBLE PRECISION)" in sql
    assert "outcome = CASE id WHEN ? THEN ?" in sql


def test_unresolvable_rows_cannot_starve_grading(tmp_path):
    # 2026-12-30 diagnosis: the grading pass read pending rows
    # oldest-first under a per-pass limit, so a residue of rows
    # whose outcomes never landed would eventually fill the
    # whole window and leave newer SETTLED rows ungraded. Six
    # unresolvable calls ahead of one resolvable call, graded
    # with a limit of 2: the settled row must still grade.
    store, challenger, _engine, tournament = _store(tmp_path)
    for i in range(6):
        _call(challenger, slug=_slug(start=WS + i * 900),
              start=WS + i * 900)
    _call(challenger, slug=_slug(start=WS + 6 * 900),
          start=WS + 6 * 900)
    tournament.record_pending()
    _outcome(store, slug=_slug(start=WS + 6 * 900), direction="UP")
    counts = {"graded": 0}
    tournament._grade_pending(counts, 2)
    assert counts["graded"] >= 1
    graded = [row for row in _rows(store, "trigger-base")
              if row["outcome"] == "UP"]
    assert len(graded) == 1
    assert graded[0]["slug"] == _slug(start=WS + 6 * 900)


def test_pending_grading_index_exists(tmp_path):
    store, _challenger, _engine, _tournament = _store(tmp_path)
    with store.connect() as conn:
        names = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name='rival_poly_tournament_rows'").fetchall()}
    assert "idx_poly_tournament_rows_pending" in names


# ---- the authoritative call record (2026-12-31) -----------------
# One record of the selected model per venue/coin/window, written
# by the sweep from the holder's own projected row.

def _seed_slots(store, *, holder=INCUMBENT_ENGINE_ID, scope="BTC:15"):
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS
                rival_poly_tournament_slots (
                scope_key TEXT PRIMARY KEY, holder_engine_id TEXT,
                updated_at TEXT NOT NULL, last_evaluated_at TEXT,
                evidence_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS
                rival_poly_tournament_slot_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_key TEXT NOT NULL, kind TEXT NOT NULL,
                from_holder TEXT, to_holder TEXT, at TEXT NOT NULL,
                evidence_json TEXT NOT NULL);
        """)
        conn.execute(
            """INSERT INTO rival_poly_tournament_slots
               (scope_key, holder_engine_id, updated_at,
                last_evaluated_at, evidence_json)
               VALUES (?,?,?,?,?)""",
            (scope, holder, ISSUED.isoformat(), None, "{}"))


def _call_records(store):
    with store.connect() as conn:
        return conn.execute(
            "SELECT * FROM rival_call_record "
            "ORDER BY window_start").fetchall()


def test_call_record_mirrors_the_holders_row(tmp_path):
    store, challenger, engine, tournament = _store(tmp_path)
    _seed_slots(store)
    slugs = _seed_composed_mix(store, challenger, engine)
    for slug in slugs.values():
        _outcome(store, slug=slug, direction="UP")
    counts = tournament.record_pending(now=WS + 7200)
    assert counts["call_record"] >= 4
    records = {row["slug"]: row for row in _call_records(store)}
    holder_rows = {row["slug"]: row
                   for row in _rows(store, INCUMBENT_ENGINE_ID)}
    agree = records[slugs["agree"]]
    source = holder_rows[slugs["agree"]]
    assert agree["holder_engine_id"] == INCUMBENT_ENGINE_ID
    for field in ("state", "direction", "entry_price",
                  "probability_up", "decided_at", "grading_basis",
                  "outcome", "net"):
        assert agree[field] == source[field], field
    assert agree["state"] == "fired"
    assert agree["outcome"] == "UP"
    assert agree["net"] is not None
    # Dispatch fields exist and start untouched.
    assert agree["sent_count"] == 0
    assert agree["first_sent_at"] is None


def test_call_record_grade_lands_on_a_later_pass(tmp_path):
    store, challenger, engine, tournament = _store(tmp_path)
    _seed_slots(store)
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.90)
    assert engine.compose_for_slug(slug) == "agree"
    tournament.record_pending(now=WS + 7200)
    record = _call_records(store)[0]
    assert record["state"] == "fired"
    assert record["outcome"] is None
    _outcome(store, slug=slug, direction="UP")
    tournament.record_pending(now=WS + 7200)
    record = _call_records(store)[0]
    assert record["outcome"] == "UP"
    assert record["net"] is not None


def test_call_record_holder_is_resolved_as_of_window_open(tmp_path):
    store, challenger, engine, tournament = _store(tmp_path)
    _seed_slots(store)
    slug_a = _call(challenger)
    _read(store, slug=slug_a, probability=0.90)
    assert engine.compose_for_slug(slug_a) == "agree"
    # The slot changes hands between the two windows.
    # Slot holders are ENGINE ids (the incumbent's engine id
    # happens to equal its model id; trigger engines' differ).
    early60_engine = "trigger-early60"
    switch_at = datetime.fromtimestamp(WS + 450, UTC).isoformat()
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO rival_poly_tournament_slot_log
               (scope_key, kind, from_holder, to_holder, at,
                evidence_json) VALUES (?,?,?,?,?,?)""",
            ("BTC:15", "promotion", INCUMBENT_ENGINE_ID,
             early60_engine, switch_at, "{}"))
        conn.execute(
            """UPDATE rival_poly_tournament_slots
               SET holder_engine_id=? WHERE scope_key=?""",
            (early60_engine, "BTC:15"))
    _call(challenger, slug=_slug(start=WS + 900), start=WS + 900,
          entry=0.70, model="polymarket-desk-trigger-early60-v1")
    tournament.record_pending(now=WS + 7200)
    records = {row["window_start"]: row
               for row in _call_records(store)}
    assert records[WS]["holder_engine_id"] == INCUMBENT_ENGINE_ID
    assert records[WS]["state"] == "fired"
    assert records[WS + 900]["holder_engine_id"] == "trigger-early60"
    assert records[WS + 900]["state"] == "fired"


def test_call_record_records_an_empty_slot_as_absence(tmp_path):
    store, challenger, engine, tournament = _store(tmp_path)
    _seed_slots(store, holder=None)
    slug = _call(challenger)
    _read(store, slug=slug, probability=0.90)
    assert engine.compose_for_slug(slug) == "agree"
    tournament.record_pending(now=WS + 7200)
    record = _call_records(store)[0]
    assert record["holder_engine_id"] is None
    assert record["state"] is None
    assert record["direction"] is None


def test_call_record_sync_writes_only_changes(tmp_path):
    # Regression (2026-12-31): the first sync upserted every
    # window in its 48-hour range on every sweep — ~3,300
    # writes per pass held a database connection long enough
    # to trip held-connection warnings in production. The
    # sync now diffs against the records as they stand and
    # writes only new or changed windows.
    store, challenger, engine, tournament = _store(tmp_path)
    _seed_slots(store)
    slugs = _seed_composed_mix(store, challenger, engine)
    for slug in slugs.values():
        _outcome(store, slug=slug, direction="UP")
    first = tournament.record_pending(now=WS + 7200)
    assert first["call_record"] >= 4
    before = {row["slug"]: row["updated_at"]
              for row in _call_records(store)}
    second = tournament.record_pending(now=WS + 7200)
    assert second["call_record"] == 0
    after = {row["slug"]: row["updated_at"]
             for row in _call_records(store)}
    assert after == before
