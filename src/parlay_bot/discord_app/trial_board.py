"""Every model on trial for one coin and timeframe, as one compact table.

The Performance page used to show five hand-picked trial rows, each its own
sentence, read with five separate 7-day queries. The authoritative trial
state already exists: the hourly promotion check stores, per exchange and
timeframe, every test model's days, independent results and paired gain
over the market where a market reference exists, else over the baseline
model (``rival_family_promotion``), and early stop records
which models were cut (``rival_family_early_stop``). This reads both (two
small point reads) and folds the exchanges into one row per model.

One row per model, never per exchange: the exchanges move together, so the
row shows the furthest clock (days, results) and the result-weighted gain,
plus on how many exchanges it is ahead.
"""
from __future__ import annotations

import json
import logging
import math
import re
import textwrap
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from parlay_bot.storage.optional_reads import optional_rows

_LOG = logging.getLogger(__name__)

MIN_DAYS = 21
MIN_RESULTS = 150
# Below this many results a gain is noise, not a verdict.
TOO_FEW = 20
# A gain smaller than this (Brier) reads as level.
LEVEL_WITHIN = 0.0005
FRESH = timedelta(hours=48)
MAX_ROWS = 14

_NAMES = {
    "regime_v1": "Trend-only",
    "regime_v2": "Trend v2",
    "regime_live_v1": "Trend learn",
    "regime_live_fast_v1": "Fast trend",
    "regime_wild_v1": "Wild-only",
    "cross_v1": "Cross-exch",
    "cross_all_v1": "Cross-all",
    "liq_v1": "Liquidity",
    "flow_v1": "Order-flow 1",
    "flow_v2": "Order-flow 2",
    "flow_v3": "Order-flow 3",
    "calib_incumbent_v1": "Calibrated",
    "archive_v1": "Archive",
    "gbm_v1": "Boosted",
    "volcal_v1": "VolCal",
    "xmarket_v1": "XMarket",
    "gaussian_nb_v1": "Naive Bayes",
    "knn21_v1": "Nearest-21",
}


def short_name(family: str) -> str:
    """A table-width everyday name; every 6-year version folds into one."""
    base = family.removesuffix("_venue")
    suffix = "/ex" if family.endswith("_venue") else ""
    if re.fullmatch(r"pooled_\d+m_[0-9a-f]+", base):
        return "6-year" + suffix
    if base.startswith("boosted_"):
        return "Boosted" + suffix
    if base.startswith("historical_"):
        return "History" + suffix
    lab = re.fullmatch(r"lab_\d+m_([0-9a-f]+)", base)
    if lab or re.fullmatch(r"Lab [0-9a-f]{6,10}", base):
        from parlay_bot.perpetuals.model_lab import family_name

        return family_name(base) + suffix
    return (_NAMES.get(base) or base[:12]) + suffix


@dataclass(frozen=True)
class TrialRow:
    name: str
    days: int
    results: int
    gain: float | None          # result-weighted Brier gain over the market price
                                # at issuance where a market reference exists,
                                # else over the baseline model (gain_basis
                                # says which; the two are never blended)
    ahead: int                  # exchanges where it is ahead
    exchanges: int              # exchanges it is scored on
    stopped: int                # exchanges where early stop cut it
    passed: bool
    after_fees_bps: float | None  # severe-cost paired gain, bps per trade
    family: str = ""              # the family behind this row (most advanced version)
    calls: int = 0                # graded up/down calls, last HIT_DAYS days
    right: int = 0                # of those, how many came true
    gain_basis: str = "market"    # "market" | "baseline": what gain compares to
    gate_status: dict = field(default_factory=dict)
    # the best scope's saved promotion gate legs (name -> passed), so the
    # Models view can show what is actually blocking qualification

    @property
    def hit_rate(self) -> float | None:
        return self.right / self.calls if self.calls >= TOO_FEW else None

    @property
    def status(self) -> str:
        if self.passed:
            return "PASSED"
        if self.exchanges and self.stopped >= self.exchanges:
            return "cut"
        if self.results < TOO_FEW or self.gain is None:
            return "early"
        if self.gain > LEVEL_WITHIN:
            return "ahead"
        if self.gain < -LEVEL_WITHIN:
            return "behind"
        return "level"


_ORDER = {"PASSED": 0, "ahead": 1, "level": 2, "early": 3, "behind": 4, "cut": 5}


def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def fold(evidence_rows, stops, *, retired=frozenset()) -> list[TrialRow]:
    """One row per model from per-exchange promotion evidence.

    ``evidence_rows``: (venue, contract, evidence dict) per exchange.
    ``stops``: (venue, contract, family) cut by early stop.
    Versions of a model that share a name (6-year versions) keep only the
    most advanced one, like the status card.
    """
    stopped: dict[str, set[tuple[str, str]]] = {}
    for venue, contract, family in stops:
        stopped.setdefault(str(family), set()).add((str(venue), str(contract)))
    families: dict[str, list] = {}
    for venue, contract, evidence in evidence_rows:
        if not isinstance(evidence, dict):
            continue
        for family, info in evidence.items():
            if is_retired(family, retired) or not isinstance(info, dict):
                continue
            targets, days = info.get("targets"), info.get("days")
            if not isinstance(targets, int) or not isinstance(days, int):
                continue
            families.setdefault(str(family), []).append((str(venue), str(contract), info))
    rows: dict[str, TrialRow] = {}
    for family, scopes in families.items():
        # Headline gain basis (owner-approved Option A, 2026-12-09):
        # the market price at issuance is preferred wherever a scope
        # actually has a market gain. Perp trial slots never do — the
        # writer stores "market_gain": None for them — so a scope with
        # no market gain falls back to forward_gain (vs the baseline
        # model) and the row is labeled with that basis. Each scope
        # contributes to exactly one pool and the row reads the market
        # pool whenever any scope contributed to it, so the two bases
        # are never blended into one number.
        market_weighted = market_weight = 0.0
        market_ahead = 0
        base_weighted = base_weight = 0.0
        base_ahead = 0
        fees_sum = fees_weight = 0.0
        for _venue, _contract, info in scopes:
            n = int(info.get("targets") or 0)
            gain = _finite(info.get("market_gain"))
            if gain is not None and n:
                market_weighted += gain * n
                market_weight += n
                market_ahead += gain > LEVEL_WITHIN
            else:
                gain = _finite(info.get("forward_gain"))
                if gain is not None and n:
                    base_weighted += gain * n
                    base_weight += n
                    base_ahead += gain > LEVEL_WITHIN
            severe = ((info.get("cost_proof") or {}).get("severe") or {})
            bps, windows = _finite(severe.get("paired_gain_bps")), int(severe.get("windows") or 0)
            if bps is not None and windows:
                fees_sum += bps * windows
                fees_weight += windows
        if market_weight:
            gain = market_weighted / market_weight
            ahead, basis = market_ahead, "market"
        elif base_weight:
            gain = base_weighted / base_weight
            ahead, basis = base_ahead, "baseline"
        else:
            gain, ahead, basis = None, 0, "market"
        cut = len(stopped.get(family, set()) & {(v, c) for v, c, _ in scopes})
        # The gate legs shown for the row are the best single scope's own
        # saved evaluation (most results, then most days) — the same rule
        # the model page uses, never a cross-exchange blend.
        best_info = max(scopes, key=lambda s: (int(s[2].get("targets") or 0),
                                               int(s[2].get("days") or 0)))[2]
        gates = best_info.get("gate_status")
        row = TrialRow(
            name=short_name(family),
            days=max(int(info["days"]) for _, _, info in scopes),
            results=max(int(info["targets"]) for _, _, info in scopes),
            gain=gain,
            ahead=ahead, exchanges=len(scopes), stopped=cut,
            passed=any(bool(info.get("qualified")) for _, _, info in scopes),
            after_fees_bps=fees_sum / fees_weight if fees_weight else None,
            family=family,
            gain_basis=basis,
            gate_status=({str(k): bool(v) for k, v in gates.items()}
                         if isinstance(gates, dict) else {}),
        )
        key = family if family.startswith("lab_") else row.name
        best = rows.get(key)
        # Several generations share a display name (for example 6-year).
        # A stopped older version must not hide an active newer challenger,
        # and a qualified version must never be masked by an unqualified one.
        priority = (row.passed, row.status != "cut", row.days, row.results)
        previous = ((best.passed, best.status != "cut", best.days, best.results)
                    if best is not None else None)
        if previous is None or priority > previous:
            rows[key] = row
    from parlay_bot.perpetuals.model_lab import family_names

    labels = family_names([r.family for r in rows.values() if r.family.startswith("lab_")])
    rows = {key: replace(row, name=labels.get(row.family, row.name)) for key, row in rows.items()}
    return sorted(rows.values(), key=lambda r: (_ORDER[r.status], -r.days, -r.results, r.name))


def _pts(gain: float | None) -> str:
    """Brier gain in points (x1000), never wider than 5 characters."""
    if gain is None:
        return "—"
    points = gain * 1000
    return f"{points:+.1f}" if abs(points) < 100 else f"{points:+.0f}"[:5]


def _count(n: int) -> str:
    """A count in at most 5 characters (1,400 · 12k · 12M), never misread."""
    if n < 10_000:
        return f"{n:,}"
    if n < 1_000_000:
        return f"{n // 1000}k"
    return f"{min(n // 1_000_000, 9999)}M"


# Discord on a phone fits about 35 monospace characters before a line
# wraps, and a wrapped table is twice as long and hard to read. So rows
# carry no status column: they are grouped under one plain heading per
# status instead (rows arrive sorted by status already).
PHONE_WIDTH = 34
GROUP_LABELS = {
    "PASSED": "✅ Passed every test",
    "ahead": "▲ Ahead of the market",
    "level": "= Level with the market",
    "early": "⏳ Too early to judge",
    "behind": "▼ Behind the market",
    "cut": "✂ Cut for losing",
}
# Rows whose gain rests on scopes with no market reference (perp slots
# never have one) are labeled against the baseline model instead, so
# a table never silently mixes the two comparisons.
BASELINE_GROUP_LABELS = {
    "PASSED": "✅ Passed every test",
    "ahead": "▲ Ahead of the baseline model",
    "level": "= Level with the baseline model",
    "early": "⏳ Too early to judge",
    "behind": "▼ Behind the baseline model",
    "cut": "✂ Cut for losing",
}


def labels_for(rows: list[TrialRow]) -> dict[str, str]:
    """The group labels matching the rows' gain basis: market wording
    unless any gain-bearing row rests on the baseline-model basis."""
    if any(r.gain is not None and r.gain_basis == "baseline" for r in rows):
        return BASELINE_GROUP_LABELS
    return GROUP_LABELS
# The contest is judged against Polymarket's own odds, not the baseline model,
# so its headings say so (the old shared labels read "behind the main
# model" on a contest table, which was never what the rows meant).
CONTEST_GROUP_LABELS = {
    "PASSED": "✅ Passed every test",
    "ahead": "▲ Ahead of Polymarket's odds",
    "level": "= Level with Polymarket's odds",
    "early": "⏳ Too early to judge",
    "behind": "▼ Behind Polymarket's odds",
    "cut": "✂ Cut for losing",
}


def _tiny_count(n: int) -> str:
    """A count in at most 4 characters: 140 · 2.1k · 12k · 3M."""
    if n < 1000:
        return str(n)
    if n < 9_950:
        return f"{n / 1000:.1f}k"
    if n < 1_000_000:
        return f"{min(n // 1000, 999)}k"
    return f"{min(n // 1_000_000, 999)}M"


def grouped(header: str, items: list[tuple[str, str]], *,
            labels: dict[str, str] | None = None) -> str:
    """A code block: the header, then each status heading and its lines."""
    labels = GROUP_LABELS if labels is None else labels
    lines, current = [header], None
    for status, line in items:
        if status != current:
            lines.append(labels.get(status, status))
            current = status
        lines.append(line)
    return "```\n" + "\n".join(lines) + "\n```\n"


def model_line(name: str, day: str, results: str, right: str, edge: str, *,
               expanded: bool = False) -> str:
    """Long descriptive names get their own line; phone-width metrics stay intact."""
    metrics = f"{day:>5} {results:>4} {right:>5} {edge:>5}"
    if not expanded:
        name = name[:11]
    if len(name) <= 11:
        return f"{name:<11} {metrics}"
    return "\n".join((*textwrap.wrap(name, width=PHONE_WIDTH, break_long_words=False),
                      f"{'':11} {metrics}"))


def table(rows: list[TrialRow]) -> str:
    """Name, day, results, right, edge; one line per model, grouped by status."""
    items = []
    for row in rows[:MAX_ROWS]:
        day = f"{min(row.days, 99)}/{MIN_DAYS}"
        rate = "—" if row.hit_rate is None else f"{row.hit_rate:.0%}"
        # Under 20 results an edge is noise (+44.8 on 10 results): say "few".
        edge = _pts(row.gain) if row.results >= TOO_FEW else "few"
        line = model_line(row.name, day, _tiny_count(row.results), rate, edge,
                          expanded=row.family.startswith("lab_"))
        items.append((row.status, line))
    text = grouped(f"{'Model':<11} {'Day':>5} {'Res':>4} {'Right':>5} {'Edge':>5}",
                   items, labels=labels_for(rows))
    if len(rows) > MAX_ROWS:
        text = text[:-4] + f"\n… and {len(rows) - MAX_ROWS} more\n```\n"
    return text


def proving_table(rows: list[TrialRow]) -> str:
    """The proving tier: each live challenger's prospective record as
    progress toward the qualification floors — graded results out of
    MIN_RESULTS, days out of MIN_DAYS, and the paired edge over the
    market price at issuance (over the baseline model where no market
    reference exists, labeled as such). A qualified
    row is not proving and never appears here; under TOO_FEW results
    the edge reads "few", never a number. Empty when no live challenger
    is left proving."""
    contenders = [r for r in rows if not r.passed]
    items = []
    for row in contenders[:MAX_ROWS]:
        res = f"{_tiny_count(row.results)}/{MIN_RESULTS}"
        day = f"{min(row.days, 99)}/{MIN_DAYS}"
        edge = _pts(row.gain) if row.results >= TOO_FEW else "few"
        metrics = f"{res:>8} {day:>5} {edge:>5}"
        name = row.name if row.family.startswith("lab_") else row.name[:11]
        if len(name) <= 11:
            line = f"{name:<11} {metrics}"
        else:
            line = "\n".join((*textwrap.wrap(name, width=PHONE_WIDTH,
                                             break_long_words=False),
                              f"{'':11} {metrics}"))
        items.append((row.status, line))
    if not items:
        return ""
    text = grouped(f"{'Model':<11} {'Res/' + str(MIN_RESULTS):>8} "
                   f"{'Day':>5} {'Edge':>5}", items, labels=labels_for(rows))
    if len(contenders) > MAX_ROWS:
        text = text[:-4] + f"\n… and {len(contenders) - MAX_ROWS} more\n```\n"
    return text


def best(rows: list[TrialRow]) -> TrialRow | None:
    """The top model here: a passed one first, else the biggest edge among
    those ahead of the market, discounted for few results (an edge on
    41 results counts for about a fifth of one on 700) so a small lucky
    sample does not outrank a long record. None when nobody is ahead."""
    passed = [r for r in rows if r.status == "PASSED"]
    if passed:
        return max(passed, key=lambda r: (r.gain or 0.0, r.results))
    ahead = [r for r in rows if r.status == "ahead" and r.gain is not None]
    return max(ahead, key=lambda r: (r.gain * r.results / (r.results + MIN_RESULTS),
                                     r.results)) if ahead else None


def leader_line(rows: list[TrialRow]) -> str:
    """The one sentence a trader wants: who is closest, and what is left."""
    passed = [r for r in rows if r.status == "PASSED"]
    if passed:
        return f"✅ **{passed[0].name}** passed every test and can become champion here."
    ahead = [r for r in rows if r.status == "ahead"]
    if not ahead:
        if any(r.gain is not None and r.gain_basis == "baseline" for r in rows):
            return "No test model is beating the baseline model here yet."
        return "No test model is beating the market here yet."
    lead = max(ahead, key=lambda r: (r.days, r.results))
    left = []
    if lead.days < MIN_DAYS:
        left.append(f"{MIN_DAYS - lead.days} more days")
    if lead.results < MIN_RESULTS:
        left.append(f"{MIN_RESULTS - lead.results} more results")
    # Aggregated fee evidence and the day count are not promotion verdicts.
    fees = (
        ", after-fee comparison unavailable" if lead.after_fees_bps is None
        else f", {'positive' if lead.after_fees_bps > 0 else 'nonpositive'} "
             "aggregate after-fee comparison"
    )
    where = f"ahead on {lead.ahead} of {lead.exchanges} exchanges{fees}"
    if left:
        need = " Still needs " + " and ".join(left) + (
            "; then all promotion checks must pass."
        )
    else:
        need = " Still requires the complete promotion checks."
    return f"Closest on current evidence: **{lead.name}** ({where}).{need}"


# The promotion gate legs the Models view names, in display order: the
# evidence's own gate_status keys and their short labels. "days" is
# rendered with the row's own count against MIN_DAYS instead of a label.
_GATE_LEG_LABELS = (("after-cost proof", "after-cost"),
                    ("calibration", "calibration"),
                    ("baseline superiority", "beats baseline"))


def gate_lines(rows: list[TrialRow]) -> str:
    """Each live model's still-failing promotion gate legs, one line each.

    Read from the evidence's saved gate_status (the best scope's own
    evaluation, carried on the row by fold()) — never recomputed here.
    A passed model has nothing failing and is skipped; a model whose
    evidence carries no gate_status is skipped rather than guessed at.
    """
    lines = []
    for row in rows[:MAX_ROWS]:
        if row.passed or not row.gate_status:
            continue
        failing = [label for key, label in _GATE_LEG_LABELS
                   if row.gate_status.get(key) is False]
        if row.gate_status.get("days") is False:
            failing.append(f"days {min(row.days, 99)}/{MIN_DAYS}")
        named = {"after-cost proof", "calibration", "baseline superiority", "days"}
        if any(v is False for k, v in row.gate_status.items() if k not in named):
            failing.append("other checks")
        if failing:
            lines.append(f"• {row.name} — still failing: {' · '.join(failing)}")
    return "\n".join(lines)


def read(store, *, asset: str, horizon: int, now: datetime | None = None,
         retired=frozenset()) -> dict:
    """Rows for this coin and timeframe, plus a count across every market.

    Two point reads on small tables (one row per exchange and timeframe).
    ``rows`` holds live contenders only (issuance switch on, not cut on
    every scope here); ``all_rows`` keeps every non-cut row for the Full
    evidence record, and ``trials``/``passed`` count the live set while
    ``trials_all``/``passed_all`` count all of it.
    """
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    since = (stamp - FRESH).isoformat()
    # Each read on its own connection: on PostgreSQL a failed read (a
    # table not created yet, a timeout) would abort a shared transaction.
    promotion_read = optional_rows(
        store, """SELECT venue,contract,asset,horizon_minutes,evidence_json
                  FROM rival_family_promotion WHERE evaluated_at>=?""",
        (since,), what="trial board promotion read")
    promotion = promotion_read or []
    stop_read = optional_rows(
        store, """SELECT venue,contract,horizon_minutes,family
                  FROM rival_family_early_stop""",
        what="trial board early-stop read")
    stop_rows = stop_read or []
    here, everywhere = [], []
    contracts = set()
    for row in promotion:
        try:
            evidence = json.loads(row["evidence_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(evidence, dict):
            evidence = {family: info for family, info in evidence.items()
                        if not _promotion_retired(family)}
        entry = (str(row["venue"]), str(row["contract"]), evidence)
        everywhere.append((entry, str(row["asset"]), int(row["horizon_minutes"])))
        if str(row["asset"]) == asset and int(row["horizon_minutes"]) == horizon:
            here.append(entry)
            contracts.add((str(row["venue"]), str(row["contract"])))
    stops_here = [(r["venue"], r["contract"], r["family"]) for r in stop_rows
                  if int(r["horizon_minutes"]) == horizon
                  and (str(r["venue"]), str(r["contract"])) in contracts]
    from parlay_bot.perpetuals.model_lab import load_family_designs

    load_family_designs(store, {family for entry, _, _ in everywhere
                               for family in (entry[2] if isinstance(entry[2], dict) else {})
                               if str(family).startswith("lab_")})
    folded_here = fold(here, stops_here, retired=retired)
    cut_here = sum(r.status == "cut" for r in folded_here)
    # A family stopped on all observed scopes cannot be presented as
    # currently "on trial". Preserve the immutable evidence and count it
    # separately, without touching actual candidate retirement policy.
    active = [r for r in folded_here if r.status != "cut"]
    # Right % is counted on the SAME exchanges as Day, Res and Edge (the ones
    # the hourly promotion check judged), so one row never mixes scopes.
    venues = sorted({venue for venue, _contract in contracts})
    rates = (hit_rates(store, asset=asset, horizon=horizon, now=stamp, venues=venues)
             if venues else {})
    partial = rates is None
    rates = rates or {}
    active = [replace(r, calls=rates.get(r.family, (0, 0))[0],
                      right=rates.get(r.family, (0, 0))[1]) for r in active]
    # The leaderboard lists live contenders only: a family whose issuance
    # switch is off can never accrue new evidence, so it leaves the active
    # table and is counted in stopped_here. Its rows stay in all_rows —
    # the stopped trial record on the Models view keeps everything.
    rows = [r for r in active if not issuance_off(r.family)]
    stopped_here = len(active) - len(rows)
    total = passed = live_total = live_passed = 0
    by_market: dict[tuple[str, int], list] = {}
    for entry, a, h in everywhere:
        by_market.setdefault((a, h), []).append(entry)
    for (a, h), entries in by_market.items():
        present = {(venue, contract) for venue, contract, _info in entries}
        market_stops = [(r["venue"], r["contract"], r["family"]) for r in stop_rows
                        if int(r["horizon_minutes"]) == h
                        and (str(r["venue"]), str(r["contract"])) in present]
        folded = fold(entries, market_stops, retired=retired)
        total += sum(row.status != "cut" for row in folded)
        passed += sum(row.passed for row in folded)
        live = [row for row in folded
                if row.status != "cut" and not issuance_off(row.family)]
        live_total += len(live)
        live_passed += sum(row.passed for row in live)
    return {"rows": rows, "all_rows": active, "markets": len(by_market),
            "trials": live_total, "trials_all": total,
            "passed": live_passed, "passed_all": passed,
            "cut_here": cut_here, "stopped_here": stopped_here,
            "stops": len(stop_rows), "venues": venues, "partial": partial,
            # A failed read (None) is not an empty table: the board must say
            # "couldn't load", never present the collapse as 0 trials.
            "unavailable": promotion_read is None or stop_read is None}


HIT_DAYS = 7


def hit_rates(store, *, asset: str, horizon: int, now: datetime | None = None,
              venues=None) -> dict[str, tuple[int, int]] | None:
    from parlay_bot.storage.read_cache import shared_reads

    wall = datetime.now(UTC)
    if now is not None and abs((now - wall).total_seconds()) > 10:
        return _hit_rates_uncached(store, asset=asset, horizon=horizon, now=now, venues=venues)
    venues = None if venues is None else tuple(sorted(set(venues)))
    # 35 minutes, the page cache's own horizon: the only systematic caller
    # is the 30-minute background warm, so a 300 s TTL expired before every
    # warm and the grouped 7-day aggregate recomputed for all 12 coin x
    # timeframe keys every cycle — the burst behind the slow-op incidents
    # (max 33.7 s, 2026-11-21). Displayed freshness is unchanged: renders
    # already sit behind the 35-minute page cache. The covering index
    # (idx_rival_model_shadow_recent_hit_cover) carries the per-read cost;
    # this carries the rate.
    return shared_reads(store).read(
        ("trial_hit_rates", asset, horizon, venues), 2100,
        lambda: _hit_rates_uncached(store, asset=asset, horizon=horizon, now=now, venues=venues))


def _hit_rates_uncached(store, *, asset: str, horizon: int, now: datetime | None = None,
                        venues=None) -> dict[str, tuple[int, int]] | None:
    """family -> (graded up/down calls, calls that came true), last HIT_DAYS days.

    The scoreboard's own rule: graded with a 0/1 outcome, not a 50/50 call.
    One grouped read on the (asset, horizon, family, issued_at) index;
    ``venues`` limits it to those exchanges (None: every exchange). None if
    the read failed, so a busy database never shows as "no calls".
    """
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    where, extra = "", ()
    if venues is not None:
        venues = tuple(sorted(set(venues)))
        if not venues:
            return {}
        where = f" AND venue IN ({','.join('?' for _ in venues)})"
        extra = venues
    try:
        with store.connect() as conn:
            rows = conn.execute(
                """SELECT family, COUNT(*) AS n,
                          SUM(CASE WHEN (probability_up>0.5 AND outcome_up=1)
                                     OR (probability_up<0.5 AND outcome_up=0)
                                   THEN 1 ELSE 0 END) AS came_true
                   FROM rival_model_shadow_forecasts
                   WHERE asset=? AND horizon_minutes=? AND issued_at>=?
                     AND settled_at IS NOT NULL AND outcome_up IN (0,1)
                     AND probability_up BETWEEN 0 AND 1 AND probability_up<>0.5"""
                + where + " GROUP BY family",
                (asset, int(horizon), (stamp - timedelta(days=HIT_DAYS)).isoformat(), *extra),
            ).fetchall()
    except Exception:  # noqa: BLE001 - a failed read is not "no calls"
        _LOG.warning("Trial hit-rate read failed %s %s min", asset, horizon)
        return None
    return {str(r["family"]): (int(r["n"]), int(r["came_true"] or 0)) for r in rows}


# The '<family>_venue' variants (#365, Nov 4) were reverted the next day
# (#366): nothing issues them, but their few old rows still get re-scored
# hourly, so they showed as "day 1/21, 5 results" forever.
REVERTED_SUFFIXES = ("_venue",)


def is_retired(family: str, retired=frozenset()) -> bool:
    """A model that can never advance: switched off, its issuer removed, or a
    Model Lab design the lab has closed."""
    if family in retired or family.endswith(REVERTED_SUFFIXES):
        return True
    if family.startswith("lab_"):
        from parlay_bot.perpetuals.model_lab import closed_families

        return family in closed_families()
    return False


def _promotion_retired(family: str) -> bool:
    """A member of the retired promotion trial (owner-ordered 2026-12-12).

    read() strips these families from the evidence before folding, so
    they leave the board at render -- the live table, the stopped
    record and the counts in one move -- not when their last
    evaluation ages out of the 48-hour window. Fail-open like
    issuance_off below: a board must never blank itself over an
    unreadable flag."""
    try:
        from parlay_bot.perpetuals.model_competition import (
            promotion_family_retired,
        )

        return promotion_family_retired(family)
    except Exception:  # noqa: BLE001 - a flag read must never break the page
        return False


def retired_families() -> frozenset[str]:
    """Test models whose issue switch is off: they can never advance."""
    try:
        from parlay_bot.perpetuals import forward_audit as fa
    except Exception:  # noqa: BLE001 - a flag read must never break the page
        return frozenset()
    return frozenset(family for family, flag in (
        ("flow_v1", "ISSUE_FLOW_CHALLENGERS"), ("flow_v2", "ISSUE_FLOW_CHALLENGERS"),
        ("flow_v3", "ISSUE_FLOW_V3_CHALLENGERS"), ("regime_v2", "ISSUE_REGIME_V2_CHALLENGERS"),
        ("liq_v1", "ISSUE_LIQ_V1_CHALLENGERS"),
    ) if not getattr(fa, flag, True))


# --- Issuance state -------------------------------------------------------
# Every trial family issues through forward_audit, each behind its own
# ISSUE_* switch (the competition funnel's own candidates share the funnel
# switch). A family whose switch is off can never accrue new evidence: the
# hourly promotion check keeps re-scoring its frozen record, so without
# this test the board parades it as a live contender forever. The split
# lives in read(), not fold(): fold() stays the pure evidence folder.
_FAMILY_ISSUE_FLAGS = {
    "archive_v1": "ISSUE_ARCHIVE_V1_CHALLENGERS",
    "gbm_v1": "ISSUE_GBM_V1_CHALLENGERS",
    "regime_v1": "ISSUE_REGIME_V1_CHALLENGERS",
    "regime_v2": "ISSUE_REGIME_V2_CHALLENGERS",
    "regime_live_v1": "ISSUE_REGIME_LIVE_V1_CHALLENGERS",
    "regime_live_fast_v1": "ISSUE_REGIME_LIVE_FAST_V1_CHALLENGERS",
    "regime_wild_v1": "ISSUE_REGIME_WILD_V1_CHALLENGERS",
    "volcal_v1": "ISSUE_VOLCAL_V1_CHALLENGERS",
    "xmarket_v1": "ISSUE_XMARKET_V1_CHALLENGERS",
    "cross_v1": "ISSUE_CROSS_V1_CHALLENGERS",
    "cross_all_v1": "ISSUE_CROSS_V1_CHALLENGERS",
    "calib_incumbent_v1": "ISSUE_CALIBRATED_CHALLENGERS",
    "flow_v1": "ISSUE_FLOW_CHALLENGERS",
    "flow_v2": "ISSUE_FLOW_CHALLENGERS",
    "flow_v3": "ISSUE_FLOW_V3_CHALLENGERS",
    "liq_v1": "ISSUE_LIQ_V1_CHALLENGERS",
    "gaussian_nb_v1": "ISSUE_COMPETITION_CHALLENGERS",
    "knn21_v1": "ISSUE_COMPETITION_CHALLENGERS",
}
_PREFIX_ISSUE_FLAGS = (
    ("pooled_", "ISSUE_POOLED_CHALLENGERS"),
    ("boosted_", "ISSUE_COMPETITION_CHALLENGERS"),
    ("historical_", "ISSUE_COMPETITION_CHALLENGERS"),
    ("lab_", "ISSUE_LAB_CHALLENGERS"),
)


def issuance_off(family: str) -> bool:
    """True when the family's issuance switch is off, so it can never
    accrue new evidence however fresh its re-scored record looks. Unknown
    families and unreadable flags read as on: a display test must never
    hide a family it cannot account for."""
    flag = _FAMILY_ISSUE_FLAGS.get(family)
    if flag is None:
        flag = next((name for prefix, name in _PREFIX_ISSUE_FLAGS
                     if family.startswith(prefix)), None)
    if flag is None:
        return False
    try:
        from parlay_bot.perpetuals import forward_audit as fa
    except Exception:  # noqa: BLE001 - a flag read must never break the page
        return False
    return not getattr(fa, flag, True)


def lab_issuance_off() -> bool:
    """True when the Model Lab's own issuance switch is off. Every lab
    design issues under the one lab_ prefix flag, so the prefix entry is
    the representative family: when it is off, the lab's open designs are
    frozen mid-trial and no new evidence accrues for them, however busy
    the lab's frozen record still looks."""
    return issuance_off("lab_")


# --- Polymarket contest -----------------------------------------------------

CONTEST_CONTRACTS = 300
CONTEST_NAMES = {"Book logistic": "Order book", "GBM + EWMA": "Formula",
                 "Jump diffusion": "Jump model", "Queue pressure": "Pressure",
                 "Odds-lag learner": "Odds-lag"}


def contest_rows(models) -> list[dict]:
    """One row per contest model, keeping its best-covered settlement source."""
    best: dict[str, dict] = {}
    for item in models or ():
        if not isinstance(item, dict) or not item.get("model"):
            continue
        current = best.get(item["model"])
        if current is None or int(item.get("contracts") or 0) > int(current.get("contracts") or 0):
            best[item["model"]] = item
    def status(m):
        if m.get("significant"):
            return "PASSED"
        if int(m.get("contracts") or 0) < TOO_FEW:
            return "early"
        gain = float(m.get("improvement") or 0)
        return "ahead" if gain > LEVEL_WITHIN else "behind" if gain < -LEVEL_WITHIN else "level"
    rows = [{**m, "status": status(m)} for m in best.values()]
    return sorted(rows, key=lambda m: (_ORDER[m["status"]], -int(m.get("contracts") or 0)))


def contest_table(rows: list[dict]) -> str:
    """Name, contracts, edge vs the odds, after-fees result; grouped by status."""
    items = []
    for m in rows[:MAX_ROWS]:
        name = str(m.get("label") or m["model"])
        name = CONTEST_NAMES.get(name, name)
        done = int(m.get("contracts") or 0)
        net = _finite(m.get("net_per_contract"))
        fees = "—" if net is None or not int(m.get("trades") or 0) else f"{net * 100:+.1f}¢"
        line = (f"{name[:11]:<11} {_tiny_count(done):>4} "
                f"{_pts(_finite(m.get('improvement'))):>5} {fees[:6]:>6}")
        items.append((m["status"], line))
    return grouped(f"{'Model':<11} {'Done':>4} {'Edge':>5} {'Fees':>6}", items,
                   labels=CONTEST_GROUP_LABELS)
