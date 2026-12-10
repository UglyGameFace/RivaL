"""One model on trial, in detail: the four questions, answered from records.

Detailed Research lists every model on trial for the chosen coin; picking
one opens this card. The card answers, in order: **Graded** (metric,
baseline, window, scope), **Winning?** (its record on that scope),
**Learning?** (its mechanism, honestly), and **Edge real?** (the actual
per-scope qualification legs from the promotion registry — never a
cross-exchange proxy). Everything comes from records RivaL already keeps:

- the hourly promotion check (``rival_family_promotion``): the trial clock,
  the deduplicated paired gain over the main model per exchange, the
  after-fees comparison, and whether it passed;
- early stop (``rival_family_early_stop``): where it was cut for losing;
- the test-model ledger (``rival_model_shadow_forecasts``): its own calls
  and the main model's call on the same candle, so hit rates, confidence
  bands and market conditions (``perp_forward_regimes``) compare like with
  like.

Venues where a model issues and is graded but the promotion check never
runs are shown with their graded record and a plain NOT EVALUATED
verdict — never silently absent, never dressed as a fail. dYdX is the
standing case and is stronger than unevaluated: it is scoped research
only (no executable-quote source exists there), so its verdict reads
RESEARCH ONLY — never promotable.

Nothing here can promote a model or place a trade.
"""
from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta

import discord

from parlay_bot.discord_app.data_dashboard import horizon_label, venue_name
from parlay_bot.discord_app.trial_board import (
    FRESH,
    LEVEL_WITHIN,
    MIN_DAYS,
    MIN_RESULTS,
    TOO_FEW,
    is_retired,
    retired_families,
    short_name,
)
from parlay_bot.perpetuals.family_governance import (
    MIN_COVERAGE,
    MIN_TRADES,
    MIN_WINDOWS,
)
from parlay_bot.perpetuals.proof_progress import scope_gate_summary
from parlay_bot.storage.optional_reads import optional_rows

HORIZONS = (5, 15, 60)
LEDGER_DAYS = 14
BANDS = ((0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 1.00))
CONDITIONS = ("quiet", "normal", "turbulent")

# Plain descriptions, written from each model's own module documentation.
HOW_IT_WORKS = {
    "Trend-only": (
        "Uses the main model's own call, but only speaks when the market is trending "
        "(the last 20 five-minute bars moved mostly one way). Tests whether the main "
        "model is only worth listening to in trends."),
    "Trend learn": (
        "Starts as a copy of the main model, then keeps learning only from trending "
        "markets, at the main model's learning speed."),
    "Fast trend": (
        "Same as Trend learn, but learns twice as fast from each trending result."),
    "Trend v2": (
        "A model trained offline only on past trending markets, used only when the "
        "market is trending now."),
    "Wild-only": (
        "Uses the main model's own call, but only in wild (high-volatility) markets, "
        "where an earlier audit saw the main model do best."),
    "Cross-exch": (
        "One learner per coin that sees every exchange at once, including how much "
        "their prices disagree, instead of one learner per exchange."),
    "Cross-all": (
        "Like Cross-exch, but one learner shared by every coin, so a lesson learned "
        "on one coin can help the others."),
    "Liquidity": (
        "Added live order-book and trading activity to the main model's price inputs, "
        "learned live. Retired Nov 11: far behind the main model and overconfident."),
    "Order-flow 1": "Price inputs plus Hyperliquid order flow and funding (retired).",
    "Order-flow 2": "A variant of Order-flow 1 (retired for overconfidence).",
    "Order-flow 3": (
        "Order flow and derivatives inputs, standardized and calibrated, the "
        "successor to the retired order-flow models."),
    "Calibrated": (
        "The main model's call pulled toward the recent up-rate, by an amount learned "
        "only from results already graded. Tests whether the main model is "
        "overconfident."),
    "6-year": (
        "A tree model trained offline on about six years of exchange history, checked "
        "against held-out data before it may run."),
    "Archive": "A model trained offline on RivaL's own verified archive of past candles.",
    "Boosted": "A gradient-boosted tree model trained offline on past candles.",
    "VolCal": (
        "One calibrated model per coin, trained offline on past candles with "
        "volatility, compression, volume-surprise, and confirmed-reversal "
        "features. Shadow-only until it earns promotion."),
    "XMarket": (
        "A separate calibrated model per coin and timeframe. Tests whether native "
        "15-minute Polymarket/Kalshi prices and exchange disagreement help predict "
        "perpetual direction. Missing inputs abstain; all calls remain shadow research."),
    "History": "A model admitted after passing a test on past data, now tested live.",
    "Naive Bayes": "A simple statistical model trained live on past results.",
    "Nearest-21": "Finds the 21 most similar past moments and predicts what they did.",
}

# How each model learns — or that it does not. Written from each model's
# own module documentation, like HOW_IT_WORKS. The improvement verdict is
# separate and uniform: no screen measures a test model's improvement
# trend, so the card says "not measured" rather than implying one.
LEARNING = {
    "Trend-only": (
        "Does not learn itself — it replays the main model's call only in "
        "trending markets. The main model underneath it is the learner."),
    "Trend learn": "Learns live: keeps updating from graded results in trending markets.",
    "Fast trend": "Learns live: updates from graded results in trending markets, twice as fast.",
    "Trend v2": "Frozen offline model — trained once on past trending markets; live results do not change it.",
    "Wild-only": (
        "Does not learn itself — it replays the main model's call only in "
        "wild markets. The main model underneath it is the learner."),
    "Cross-exch": "Learns live: one learner per coin updates from graded outcomes across exchanges.",
    "Cross-all": "Learns live: one shared learner updates from graded outcomes on every coin.",
    "Liquidity": "Learned live from order-book and activity inputs (retired).",
    "Order-flow 1": "Learned live from order flow (retired).",
    "Order-flow 2": "Learned live from order flow (retired).",
    "Order-flow 3": "Inputs are standardized and calibrated from live order flow.",
    "Calibrated": "Learns live: how far to pull the main model's call is learned from graded results only.",
    "6-year": (
        "Frozen offline model — trained once on about six years of history. "
        "Live results never change it; a retrain would be a new model with a new record."),
    "Archive": "Frozen offline model — trained once on RivaL's verified archive; live results do not change it.",
    "Boosted": "Frozen offline model — trained once on past candles; live results do not change it.",
    "VolCal": "Frozen offline model — trained once per coin on past candles; live results do not change it.",
    "XMarket": "Fit offline per import; live results do not update it.",
    "History": "Frozen offline model — admitted on past data; live results do not change it.",
    "Naive Bayes": "Learns live: refits on past results as new ones are graded.",
    "Nearest-21": "Learns live: refits on matured live labels as they arrive.",
}


def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _families(store, asset: str, now: datetime) -> tuple[dict[str, dict[int, list]], bool]:
    """(name -> horizon -> [(venue, contract, quote, family, info, selected)], read_failed).

    Best version per name. ``read_failed`` is True when the promotion read
    itself failed (optional_rows returned None): the mapping is then empty
    because it is unknown, not because nothing is on trial. ``selected``
    carries the registry's own selection for that scope (the row's status
    is ``promoted_paper`` and its selected family is this one), so the
    card's verdict reads the registry instead of inferring it.
    """
    since = (now - FRESH).isoformat()
    rows_read = optional_rows(
        store, """SELECT venue,contract,quote,horizon_minutes,status,selected_family,evidence_json
                  FROM rival_family_promotion WHERE asset=? AND evaluated_at>=?""",
        (asset, since), what="model page promotion read")
    rows = rows_read or []
    retired = retired_families()
    from parlay_bot.perpetuals.model_lab import load_family_designs

    parsed = []
    for row in rows:
        try:
            evidence = json.loads(row["evidence_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(evidence, dict):
            parsed.append((row, evidence))
    load_family_designs(store, {f for _, evidence in parsed for f in evidence
                               if str(f).startswith("lab_")})
    found: dict[str, dict[int, dict[str, list]]] = {}
    for row, evidence in parsed:
        for family, info in evidence.items():
            if (is_retired(family, retired) or not isinstance(info, dict)
                    or not isinstance(info.get("targets"), int)
                    or not isinstance(info.get("days"), int)):
                continue
            key = family if family.startswith("lab_") else short_name(family)
            selected = (str(row["status"]) == "promoted_paper"
                        and str(row["selected_family"] or "") == family)
            found.setdefault(key, {}).setdefault(
                int(row["horizon_minutes"]), {}).setdefault(family, []).append(
                    (str(row["venue"]), str(row["contract"]), str(row["quote"]),
                     family, info, selected))
    out: dict[str, dict[int, list]] = {}
    for name, horizons in found.items():
        for horizon, versions in horizons.items():
            best = max(versions.values(), key=lambda scopes: (
                max(s[4]["days"] for s in scopes), max(s[4]["targets"] for s in scopes)))
            out.setdefault(name, {})[horizon] = best
    return out, rows_read is None


def trial_models(store, asset: str, now: datetime | None = None) -> list[str]:
    """Every model on trial for this coin, longest-running first (one point read)."""
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    found, _read_failed = _families(store, asset, stamp)
    return sorted(found, key=lambda name: (
        -max(max(s[4]["days"] for s in scopes) for scopes in found[name].values()), name))


def _ledger(store, *, asset: str, horizon: int, family: str, since: str,
            until: str) -> list | None:
    """Graded calls grouped by exchange, confidence band and condition.

    None when the read failed (not "no calls"): the page says so.
    """
    from parlay_bot.perpetuals.forward_audit import MODEL

    return optional_rows(store,
        """SELECT s.venue,
                  CASE WHEN ABS(s.probability_up-0.5)<0.05 THEN 0
                       WHEN ABS(s.probability_up-0.5)<0.10 THEN 1
                       WHEN ABS(s.probability_up-0.5)<0.15 THEN 2 ELSE 3 END AS band,
                  COALESCE(r.regime,'unknown') AS regime,
                  COUNT(*) AS n,
                  SUM(CASE WHEN s.probability_up>0.5 THEN s.probability_up
                           ELSE 1-s.probability_up END) AS said,
                  SUM(CASE WHEN (s.probability_up>0.5 AND s.outcome_up=1)
                             OR (s.probability_up<0.5 AND s.outcome_up=0)
                           THEN 1 ELSE 0 END) AS right_calls,
                  SUM(CASE WHEN (s.incumbent_up>0.5 AND s.outcome_up=1)
                             OR (s.incumbent_up<0.5 AND s.outcome_up=0)
                           THEN 1 ELSE 0 END) AS main_right,
                  SUM(s.model_brier) AS model_sum,
                  SUM(s.incumbent_brier) AS main_sum
           FROM rival_model_shadow_forecasts s
           LEFT JOIN perp_forward_regimes r
             ON r.venue=s.venue AND r.contract=s.contract AND r.quote=s.quote
            AND r.horizon_minutes=s.horizon_minutes AND r.model_version=?
            AND r.reference_opened_at=s.reference_opened_at
           WHERE s.asset=? AND s.horizon_minutes=? AND s.family=?
             AND s.issued_at>=? AND s.issued_at<=?
             AND s.settled_at IS NOT NULL AND s.outcome_up IN (0,1)
             AND s.probability_up BETWEEN 0 AND 1 AND s.probability_up<>0.5
             AND s.model_brier BETWEEN 0 AND 1 AND s.incumbent_brier BETWEEN 0 AND 1
           GROUP BY 1,2,3""",
        (MODEL, asset, horizon, family, since, until), what="model page ledger read")


def _venue_ledger(store, *, asset: str, horizon: int, family: str, since: str,
                  until: str, evaluated: set[str]) -> list[dict]:
    """Graded record on venues with NO promotion scope at this horizon.

    Same validity filters as the ledger above, grouped per venue. These
    venues grade the model's calls but the promotion check never runs
    there, so no gate verdict exists for them — the card shows the record
    and says NOT EVALUATED instead of leaving the venue invisible.
    """
    rows = optional_rows(store,
        """SELECT s.venue, COUNT(*) AS n,
                  SUM(CASE WHEN (s.probability_up>0.5 AND s.outcome_up=1)
                             OR (s.probability_up<0.5 AND s.outcome_up=0)
                           THEN 1 ELSE 0 END) AS right_calls,
                  SUM(s.model_brier) AS model_sum,
                  SUM(s.incumbent_brier) AS main_sum
           FROM rival_model_shadow_forecasts s
           WHERE s.asset=? AND s.horizon_minutes=? AND s.family=?
             AND s.issued_at>=? AND s.issued_at<=?
             AND s.settled_at IS NOT NULL AND s.outcome_up IN (0,1)
             AND s.probability_up BETWEEN 0 AND 1 AND s.probability_up<>0.5
             AND s.model_brier BETWEEN 0 AND 1 AND s.incumbent_brier BETWEEN 0 AND 1
           GROUP BY s.venue""",
        (asset, horizon, family, since, until), what="model page venue ledger read")
    out = []
    for row in rows or []:
        venue = str(row["venue"])
        n = int(row["n"])
        if venue in evaluated or not n:
            continue
        out.append({"venue": venue, "n": n, "right": int(row["right_calls"] or 0),
                    "edge": (float(row["main_sum"] or 0) - float(row["model_sum"] or 0)) / n})
    return sorted(out, key=lambda u: -u["n"])


def _empty() -> dict:
    return {"n": 0, "said": 0.0, "right": 0, "main_right": 0, "model_sum": 0.0,
            "main_sum": 0.0}


def _add(into: dict, row) -> None:
    into["n"] += int(row["n"])
    into["said"] += float(row["said"] or 0)
    into["right"] += int(row["right_calls"] or 0)
    into["main_right"] += int(row["main_right"] or 0)
    into["model_sum"] += float(row["model_sum"] or 0)
    into["main_sum"] += float(row["main_sum"] or 0)


def model_report(store, asset: str, name: str, now: datetime | None = None) -> dict | None:
    """Everything the model page shows, or None if this model is not on trial here.

    One promotion read, one stop read, and one grouped ledger read per
    timeframe (14 days, on the (asset,horizon,family,issued_at) index).
    """
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    models, families_unavailable = _families(store, asset, stamp)
    if families_unavailable:
        # A failed read is not "not on trial": say so, so the page can.
        return {"asset": asset, "name": name, "horizons": {},
                "ledger_days": LEDGER_DAYS, "unavailable": True}
    found = models.get(name)
    if found is None:
        legacy = re.fullmatch(r"Lab ([0-9a-f]{6,10})", name)
        matches = [key for key in models if legacy and key.startswith("lab_")
                   and key.rsplit("_", 1)[-1].startswith(legacy.group(1))]
        if len(matches) == 1:
            name = matches[0]
            found = models[name]
    if not found:
        return None
    since = (stamp - timedelta(days=LEDGER_DAYS)).isoformat()
    horizons: dict[int, dict] = {}
    # Every read on its own connection (see storage.optional_reads): one
    # slow ledger read must not turn the other timeframes into "no calls".
    stop_read = optional_rows(
        store, "SELECT venue,contract,horizon_minutes,family "
               "FROM rival_family_early_stop",
        what="model page early-stop read")
    stops_known = stop_read is not None
    stops = {(str(r["venue"]), str(r["contract"]), int(r["horizon_minutes"]),
              str(r["family"]))
             for r in stop_read or []}
    for horizon in HORIZONS:
        scopes = found.get(horizon)
        if not scopes:
            continue
        family = scopes[0][3]
        weighted = weight = 0.0
        base_weighted = base_weight = 0.0
        exchanges = []
        fees: dict[str, list[float]] = {}
        best_scope = None
        for venue, contract, quote, _family, info, selected in scopes:
            # Headline gain basis (owner-approved Option A, 2026-12-09):
            # vs the market price at issuance where the scope has a
            # market gain; perp scopes never do (market_gain is None),
            # so they fall back to forward_gain vs the baseline model,
            # labeled by basis and never blended with the market
            # aggregate.
            n = int(info["targets"])
            gain = _finite(info.get("market_gain"))
            if gain is not None and n:
                weighted += gain * n
                weight += n
            else:
                gain = _finite(info.get("forward_gain"))
                if gain is not None and n:
                    base_weighted += gain * n
                    base_weight += n
            cut = ((venue, contract, horizon, family) in stops
                   if stops_known else None)
            exchanges.append({"venue": venue, "results": n, "gain": gain,
                              "days": int(info["days"]), "cut": cut,
                              "passed": bool(info.get("qualified"))})
            if (best_scope is None or (n, int(info["days"]))
                    > (best_scope[4]["targets"], best_scope[4]["days"])):
                best_scope = (venue, contract, quote, family, info, selected)
            for scenario, proof in (info.get("cost_proof") or {}).items():
                bps = _finite((proof or {}).get("paired_gain_bps"))
                windows = int((proof or {}).get("windows") or 0)
                if bps is not None and windows:
                    part = fees.setdefault(str(scenario), [0.0, 0])
                    part[0] += bps * windows
                    part[1] += windows
        rows = _ledger(store, asset=asset, horizon=horizon, family=family,
                       since=since, until=stamp.isoformat())
        ledger_ok = rows is not None
        rows = rows or []
        overall, bands = _empty(), [_empty() for _ in BANDS]
        conditions: dict[str, dict] = {}
        for row in rows:
            _add(overall, row)
            _add(bands[int(row["band"])], row)
            _add(conditions.setdefault(str(row["regime"]), _empty()), row)
        # The card's gate legs are the BEST single scope's own saved
        # evaluation, validated by the proof module's reader — never a
        # cross-exchange average or max (the Phase 0 proxy checklist's
        # defect), and never a recomputation of the gate.
        gate = scope_gate_summary(family, best_scope[4], selected=best_scope[5])
        horizons[horizon] = {
            "family": family,
            "days": max(e["days"] for e in exchanges),
            "results": max(e["results"] for e in exchanges),
            "gain": (weighted / weight if weight else
                     base_weighted / base_weight if base_weight else None),
            "gain_basis": ("market" if weight else
                           "baseline" if base_weight else "market"),
            "ahead": sum((e["gain"] or 0) > LEVEL_WITHIN for e in exchanges),
            "exchanges": sorted(exchanges, key=lambda e: -e["results"]),
            "cut": sum(1 for e in exchanges if e["cut"]),
            "cut_unknown": any(e["cut"] is None for e in exchanges),
            "passed": any(e["passed"] for e in exchanges),
            "fees": {k: v[0] / v[1] for k, v in fees.items() if v[1]},
            "fee_windows": {k: v[1] for k, v in fees.items()},
            "ledger": overall, "ledger_ok": ledger_ok,
            "bands": bands, "conditions": conditions,
            "scope": {"venue": best_scope[0], "contract": best_scope[1],
                      "quote": best_scope[2]},
            "scope_fees": best_scope[4].get("cost_proof") or {},
            "gate": gate,
            "unevaluated": _venue_ledger(
                store, asset=asset, horizon=horizon, family=family,
                since=since, until=stamp.isoformat(),
                evaluated={e["venue"] for e in exchanges}),
        }
    from parlay_bot.perpetuals.model_lab import family_names

    labels = family_names([f for f in models if f.startswith("lab_")])
    return {"asset": asset, "name": labels.get(name, name),
            "horizons": horizons, "ledger_days": LEDGER_DAYS}


# --- page -------------------------------------------------------------------

def _pts(gain: float | None) -> str:
    if gain is None:
        return "—"
    points = gain * 1000
    return f"{points:+.1f}" if abs(points) < 100 else f"{points:+.0f}"[:5]


def _rate(right: int, n: int) -> str:
    if n < TOO_FEW:
        return "few"
    rate = right / n
    return "100%" if rate >= .9995 else f"{rate:.1%}"   # at most 5 characters


def _status(h: dict) -> str:
    if h["passed"]:
        return "PASSED"
    if h["exchanges"] and h["cut"] >= len(h["exchanges"]):
        return "cut"
    if h["results"] < TOO_FEW or h["gain"] is None:
        return "early"
    return ("ahead" if h["gain"] > LEVEL_WITHIN
            else "behind" if h["gain"] < -LEVEL_WITHIN else "level")


def _lead(report: dict) -> tuple[int, dict]:
    """The timeframe it has the most evidence on."""
    return max(report["horizons"].items(), key=lambda kv: (kv[1]["days"], kv[1]["results"]))


def _standing(report: dict) -> str:
    horizon, h = _lead(report)
    status = _status(h)
    opponent = ("the market" if h.get("gain_basis") != "baseline"
                else "the baseline model")
    where = (f"ahead of {opponent} on {h['ahead']} of {len(h['exchanges'])} exchanges"
             if h["gain"] is not None else "no paired score yet")
    if status == "PASSED":
        verdict = "✅ **Passed every test** and can become champion here."
    elif status == "cut":
        verdict = "🛑 **Cut for losing** on every exchange it ran on."
    else:
        verdict = {"ahead": "🟢 **Ahead so far**", "level": "⚪ **About level**",
                   "behind": f"🔴 **Behind {opponent}**",
                   "early": "⏳ **Too early to judge**"}[status] + ", not proven."
    scope = h.get("scope") or {}
    scope_line = (f" · best scope {scope['venue']} · {report['asset']} · {scope['quote']}"
                  if scope else "")
    return (f"{verdict}\n{horizon_label(horizon, 'adjective')}: day {h['days']}/{MIN_DAYS} · "
            f"{h['results']:,}/{MIN_RESULTS} results (best single exchange) · {where}"
            f"{scope_line}")


def _timeframes(report: dict) -> str:
    # 34 characters: one line per timeframe on a phone.
    lines = [f"{'TF':<4} {'Right':>5} {'Base':>5} {'Edge':>5} {'Res':>5} {'Day':>5}"]
    for horizon in HORIZONS:
        h = report["horizons"].get(horizon)
        if h is None:
            lines.append(f"{horizon:>3}m {'—':>5} {'—':>5} {'—':>5} {'0':>5} {'—':>5}")
            continue
        led = h["ledger"]
        results = f"{h['results']:,}" if h["results"] < 10_000 else f"{h['results'] // 1000}k"
        right, main = ((_rate(led["right"], led["n"]), _rate(led["main_right"], led["n"]))
                       if h.get("ledger_ok", True) else ("?", "?"))
        lines.append(f"{horizon:>3}m {right:>5} "
                     f"{main:>5} {_pts(h['gain']):>5} "
                     f"{results:>5} {min(h['days'], 99):>2}/{MIN_DAYS}")
    return ("```\n" + "\n".join(lines) + "\n```\n"
            f"-# Right = its calls that came true, Base = the baseline model on the same "
            f"candles (last {report['ledger_days']} days, all exchanges summed). "
            "Res/Day = the best single exchange's trial record. Edge "
            "(Brier pts) = less error than the market price at issuance "
            "(than the baseline model where no market reference exists). "
            "? = couldn't read right now, try Refresh.")


def _exchanges(report: dict) -> tuple[str, str]:
    horizon, h = _lead(report)
    lines = [f"{'Exchange':<12} {'Res':>5} {'Edge':>5} Now"]
    for e in h["exchanges"][:12]:
        now = ("PASSED" if e["passed"] else "cut" if e["cut"]
               else "early" if e["results"] < TOO_FEW or e["gain"] is None
               else "ahead" if e["gain"] > LEVEL_WITHIN
               else "behind" if e["gain"] < -LEVEL_WITHIN else "level")
        lines.append(f"{venue_name(e['venue'])[:12]:<12} {e['results']:>5,} {_pts(e['gain']):>5} {now}")
    return (f"🏦 By exchange ({horizon_label(horizon, 'adjective')})",
            "```\n" + "\n".join(lines) + "\n```")


def _confidence(report: dict) -> str:
    _, h = _lead(report)
    judged = [b for b in h["bands"] if b["n"] >= TOO_FEW]
    if not judged:
        return "Too few graded calls to check its confidence yet."
    lines = [f"{'It said':<8} {'Came true':>9} {'Base':>6} {'Calls':>6}"]
    for (low, high), band in zip(BANDS, h["bands"]):
        label = f"{low:.0%}–{high:.0%}" if high < 1 else f"{low:.0%}+"
        enough = band["n"] >= TOO_FEW
        true = f"{band['right'] / band['n']:.0%}" if enough else "too few"
        main = f"{band['main_right'] / band['n']:.0%}" if enough else "—"
        lines.append(f"{label:<8} {true:>9} {main:>6} {band['n']:>6,}")
    calls = sum(b["n"] for b in judged)
    said = sum(b["said"] for b in judged) / calls
    happened = sum(b["right"] for b in judged) / calls
    noise = 2 * math.sqrt(max(happened * (1 - happened), 1e-9) / calls)
    if abs(happened - said) <= noise:
        verdict = f"✅ **Honest:** says {said:.0%} on average, right {happened:.0%}."
    elif happened < said:
        verdict = (f"⚠️ **Overconfident:** says {said:.0%} on average, right only "
                   f"{happened:.0%}.")
    else:
        verdict = f"**Underconfident:** says {said:.0%} on average, right {happened:.0%}."
    return (verdict + "\n```\n" + "\n".join(lines) + "\n```\n"
            "-# Base = how often the baseline model was right on those same calls.")


def _conditions(report: dict) -> str | None:
    _, h = _lead(report)
    rows = [(k, h["conditions"][k]) for k in CONDITIONS if k in h["conditions"]]
    if not rows:
        return None
    lines = [f"{'Market':<9} {'Right':>6} {'Base':>6} {'Edge vs base':>12} {'Calls':>6}"]
    for key, c in rows:
        enough = c["n"] >= TOO_FEW
        edge = (c["main_sum"] - c["model_sum"]) / c["n"] if enough else None
        lines.append(f"{key.title():<9} {_rate(c['right'], c['n']):>6} "
                     f"{_rate(c['main_right'], c['n']):>6} {_pts(edge):>12} {c['n']:>6,}")
    return ("```\n" + "\n".join(lines) + "\n```\n"
            "-# Edge vs base (Brier pts) = less error than the baseline model on the "
            "same calls. A lead in one condition is a clue, not proof.")


_PLAIN_CONDITION = {"quiet": "calm", "normal": "normal", "turbulent": "wild"}


def why(report: dict) -> str | None:
    """Why this model is ahead of or behind the baseline model, from its own results.

    Same graded calls as the tables above (last LEDGER_DAYS days): which
    market condition its edge (or loss) comes from, whether its confident
    calls beat the baseline model's on the same targets, and its best timeframe.
    Only parts with at least TOO_FEW calls are used; nothing is guessed.
    """
    horizon, h = _lead(report)
    led = h["ledger"]
    if led["n"] < TOO_FEW or not h.get("ledger_ok", True):
        return None
    total = (led["main_sum"] - led["model_sum"]) / led["n"]
    direction = ("ahead of" if total > LEVEL_WITHIN else "behind" if total < -LEVEL_WITHIN
                 else "level with")
    lines = [(f"On its {horizon_label(horizon, 'adjective')} calls it is **{direction}** the baseline model "
              f"({_pts(total)} points over {led['n']:,} graded calls).")]
    parts = []
    for key in CONDITIONS:
        c = h["conditions"].get(key)
        if c and c["n"] >= TOO_FEW:
            parts.append((key, (c["main_sum"] - c["model_sum"]) / c["n"], c["n"],
                          c["main_sum"] - c["model_sum"]))
    if parts:
        # The condition that moves the total most, in the total's direction.
        lead = (max(parts, key=lambda p: p[3]) if total >= 0
                else min(parts, key=lambda p: p[3]))
        others = [p for p in parts if p[0] != lead[0]]
        line = (f"Most of that comes from **{_PLAIN_CONDITION[lead[0]]} markets** "
                f"({_pts(lead[1])} on {lead[2]:,} calls)")
        if others:
            # Name where it does worst when it is ahead (and best when it is
            # behind): that is where its weakness (or hope) is.
            against = [p for p in others if (p[1] < 0) == (total >= 0)]
            other = (min(against, key=lambda p: p[1]) if total >= 0 and against
                     else max(against, key=lambda p: p[1]) if against
                     else max(others, key=lambda p: p[2]))
            word = ("but it loses in" if total >= 0 and other[1] < 0
                    else "but it wins in" if total < 0 and other[1] > 0 else "in")
            line += (f"; {word} {_PLAIN_CONDITION[other[0]]} markets "
                     f"({_pts(other[1])} on {other[2]:,} calls)")
        lines.append(line + ".")
    sure = [b for b in h["bands"][2:] if b["n"] >= TOO_FEW]
    if sure:
        n = sum(b["n"] for b in sure)
        mine = sum(b["right"] for b in sure) / n
        main = sum(b["main_right"] for b in sure) / n
        verb = ("beat" if mine > main + 0.01 else "trailed" if mine < main - 0.01
                else "matched")
        lines.append(f"When it is confident (60%+), its calls came true {mine:.0%} vs the "
                     f"baseline model's {main:.0%} on the same targets ({n:,} calls): it {verb} it.")
    gains = {hz: x["gain"] for hz, x in report["horizons"].items()
             if x["gain"] is not None and x["results"] >= TOO_FEW}
    if len(gains) > 1:
        best = max(gains, key=gains.get)
        lines.append(f"Best timeframe so far: {best}-min ({_pts(gains[best])} points).")
    lines.append(f"-# Last {report['ledger_days']} days of graded calls. A pattern here is a "
                 "lead to watch, not proof.")
    return "\n".join(lines)


def _graded(report: dict) -> str:
    """Question 1 — Graded: metric, baseline, window, and the one scope
    whose own saved evaluation the gate legs below are read from."""
    horizon, h = _lead(report)
    scope = h.get("scope") or {}
    return (
        "**Metric:** paired Brier (probability error) against the baseline model, "
        "on the same targets, plus the qualification legs below. The headline "
        "comparison is the market price at issuance (see the timeframe table).\n"
        "**Window:** last 30 days, deduplicated targets, judged per single "
        "market scope — never pooled across exchanges.\n"
        f"**Best scope:** {venue_name(scope.get('venue')) if scope.get('venue') else '—'} · {report['asset']} · "
        f"{scope.get('quote', '—')} · {horizon_label(horizon, 'adjective')}. The legs in “Edge real?” "
        "are this scope's own saved evaluation."
    )


def _learning(report: dict) -> str:
    """Question 3 — Learning: the mechanism, and the honest verdict that
    no screen measures a test model's improvement trend."""
    line = LEARNING.get(report["name"]) or (
        "A Model Lab design; whether it updates from live results follows "
        "its design record (Detailed Research → lineage).")
    return (f"{line}\n"
            "**Getting better over time? Not measured** for test models — "
            "RivaL records their score, not a trend, so no screen can "
            "honestly claim improvement.")


# The gate's own leg labels, in the gate's conjunction order. The first
# failing leg is the one the verdict names.
_LEG_LABELS = (
    ("future_outcomes", "outcomes"),
    ("beats_baselines", "baselines"),
    ("quote_coverage", "quotes"),
    ("after_cost_paper", "cost"),
    ("valid_records", "records"),
)


def _gate_legs(report: dict) -> str:
    """Question 4 — Edge real: the actual qualification legs for the best
    single scope, read from that scope's saved evaluation exactly as the
    proof module validates it. No leg is recomputed here."""
    horizon, h = _lead(report)
    gate = h.get("gate") or {}
    scope = h.get("scope") or {}
    where = (f"{venue_name(scope.get('venue')) if scope.get('venue') else '—'} · {report['asset']} · "
             f"{scope.get('quote', '—')} · {horizon_label(horizon, 'adjective')}")
    # The early-stop line renders in EVERY branch: a failed stop read must
    # say "unknown" even when the gate evidence itself is unreadable, and
    # must never read as "never cut" (read-honesty rule).
    if h["cut"]:
        cut_line = (f"🛑 Cut for losing on {h['cut']} of "
                    f"{len(h['exchanges'])} exchanges (early stop).")
    elif h.get("cut_unknown"):
        cut_line = "❔ Early-stop status unknown — that record couldn't be read."
    else:
        cut_line = "✅ Never cut for losing."
    if not gate.get("valid"):
        return (f"⚠️ The saved evaluation for the best scope ({where}) can't "
                f"be read as a verdict ({gate.get('reason', 'no saved evaluation')}). "
                f"No qualification claim is made from it.\n{cut_line}")
    checks = gate["checks"]
    def tick(ok: bool) -> str:
        return "✅" if ok else "⬜"
    lines = [
        (f"{tick(checks['future_outcomes'])} Outcomes: {gate['targets']:,}/{MIN_WINDOWS} "
         f"independent targets · day {gate['days']} ({MIN_DAYS} required)"),
        (f"{tick(checks['beats_baselines'])} Baselines: paired error gain "
         f"{_pts(gate['gain'])} vs the baseline model"
         + (f" · market gain {_pts(gate['market_gain'])} vs the market price "
            "at issuance" if gate.get("market_gain") is not None else "")
         + f" · calibration {'passed' if gate['calibrated'] else 'not passed'}"),
        (f"{tick(checks['quote_coverage'])} Quotes: {gate['eligible_quotes']:,}/{MIN_WINDOWS} "
         f"eligible · {gate['closed_quotes']:,}/{MIN_WINDOWS} with matched exits · "
         f"coverage {gate['quote_coverage']:.0%} (needs {MIN_COVERAGE:.0%}) · "
         f"{gate['trades']}/{MIN_TRADES} trades"),
        (f"{tick(checks['after_cost_paper'])} Cost: severe "
         f"{'✅' if gate['severe_ok'] else '⬜'} · conservative "
         f"{'✅' if gate['conservative_ok'] else '⬜'} — a scenario counts "
         "only when its paper-cost proof qualified with both lower bounds "
         "above zero (detail in After costs below)"),
        (f"{tick(checks['valid_records'])} Records: {gate['invalid_rows']} "
         "invalid rows (needs 0)"),
    ]
    if gate["qualified_paper"]:
        lines.append("✅ **QUALIFIED (paper)** — the registry selected this "
                     "model for this scope. Paper only: real fills are not verified.")
    elif all(checks.values()):
        lines.append("⬜ **Every leg passes in this scope, but the registry has "
                     "not selected this model here** — only the single best "
                     "qualified model per scope is selected, so this is not "
                     "a qualification.")
    else:
        first = next(label for key, label in _LEG_LABELS if not checks[key])
        lines.append(f"⬜ **NOT QUALIFIED** — first failing leg: {first}.")
    lines.append(cut_line)
    lines.append(f"-# Scope: {where} · the gate runs per single scope; "
                 "other scopes have their own legs.")
    return "\n".join(lines)


def _after_cost(report: dict) -> str:
    """The permanent after-cost line for the best scope (this replaces the
    old After-Cost Check button's job on the model card): the scope's own
    saved cost proof, severe and conservative, with lower bounds."""
    _horizon, h = _lead(report)
    gate = h.get("gate") or {}
    info_fees = h.get("scope_fees") or {}
    lines = []
    for scenario, label in (("severe", "Severe costs (80 bps + venue fees)"),
                            ("conservative", "Normal costs (14 bps + venue fees)")):
        proof = info_fees.get(scenario) or {}
        bps = _finite(proof.get("paired_gain_bps"))
        windows = int(proof.get("windows") or 0)
        if bps is None or not windows:
            lines.append(f"**{label}:** not measured in this scope yet "
                         "(needs matched entry and exit quotes).")
            continue
        line = (f"**{label}:** paired {bps:+.1f} bps per trade over "
                f"{windows:,} windows")
        lower = _finite(proof.get("candidate_net_lower_bps"))
        if lower is not None:
            line += f" · its own net lower bound {lower:+.1f} bps"
        lines.append(line + ".")
    if gate.get("valid"):
        state = ("both scenarios qualified" if gate["checks"]["after_cost_paper"]
                 else "not qualified in this scope")
        lines.append(f"-# Paper-cost verdict for this scope: {state}. "
                     "Assumed fees — real fills are NOT verified.")
    return "\n".join(lines)


def _unevaluated_text(report: dict) -> str | None:
    """Venues that grade this model but never promotion-evaluate it.

    dYdX is the standing case and is formally scoped out (owner-approved
    2026-11-29, policy audit decision 2): no executable-quote source
    exists for it, so no family there can ever meet the quote-coverage
    leg and promotion is not offered — the verdict is RESEARCH ONLY,
    never promotable. Other venues without a recorded evaluation keep
    the plain NOT EVALUATED verdict, which is not a fail either.
    """
    horizon, h = _lead(report)
    venues = h.get("unevaluated") or []
    if not venues:
        return None
    lines = []
    for u in venues:
        if u["venue"] == "dydx":
            reason = ("RivaL has no executable-quote source for dYdX (no "
                      "book adapter), so no family there can ever meet "
                      "the quote-coverage leg; dYdX is scoped as research "
                      "only — its calls are graded, but promotion is not "
                      "offered there.")
            verdict = "**Verdict: RESEARCH ONLY — never promotable.**"
        else:
            reason = ("No promotion evaluation is recorded for this scope, "
                      "so no gate verdict exists for it.")
            verdict = "**Verdict: NOT EVALUATED — that is not a fail.**"
        lines.append(
            f"**{venue_name(u['venue'])}** ({horizon_label(horizon, 'adjective')}, last {report['ledger_days']} days): "
            f"{u['n']:,} graded calls · right {_rate(u['right'], u['n'])} · "
            f"edge vs baseline {_pts(u['edge'])} (Brier pts)\n{reason} "
            f"{verdict}")
    return "\n".join(lines)


def model_embed(report: dict | None, *, asset: str, name: str) -> discord.Embed:
    name = (report or {}).get("name") or (short_name(name)
        if name.startswith(("lab_", "Lab ")) else name)
    if report is not None and report.get("unavailable"):
        return discord.Embed(
            title=f"🧪 {name} · {asset}",
            description="⚠️ Couldn't load this model's trial record right now — "
                        "the read failed. That is not an empty record; press Refresh.",
            color=discord.Color.orange())
    if report is None or not report["horizons"]:
        return discord.Embed(
            title=f"🧪 {name} · {asset}",
            description="This model has no recent trial results here. It may have been "
                        "retired, or the hourly check hasn't scored it yet.",
            color=discord.Color.light_grey())
    how = HOW_IT_WORKS.get(name)
    if how is None:
        from parlay_bot.perpetuals.model_lab import describe_family

        family = next((h["family"] for h in report["horizons"].values()), "")
        found = describe_family(family)
        how = ("A design RivaL's Model Lab picked itself. " + found) if found else None
    embed = discord.Embed(
        title=f"🧪 {name} · {asset} · model detail",
        description=(f"{how or 'A test model running beside the baseline model.'}"
                     f"\n\n{_standing(report)}"),
        color=discord.Color.blurple(),
    )
    # The four questions, in order (menu untangle Phase 3): Graded,
    # Winning?, Learning?, Edge real? — then the permanent after-cost
    # line and the deeper evidence (confidence, why, conditions).
    embed.add_field(name="🎯 Graded — how it's scored", value=_graded(report),
                    inline=False)
    embed.add_field(name="🏆 Winning? — accuracy by timeframe",
                    value=_timeframes(report), inline=False)
    title, table = _exchanges(report)
    embed.add_field(name=title, value=table, inline=False)
    unevaluated = _unevaluated_text(report)
    if unevaluated:
        embed.add_field(name="🛰️ Graded but never promotion-evaluated",
                        value=unevaluated, inline=False)
    embed.add_field(name="🧠 Learning?", value=_learning(report), inline=False)
    embed.add_field(name="🏁 Edge real? — qualification checks (best scope)",
                    value=_gate_legs(report), inline=False)
    embed.add_field(name="💸 After costs (best scope)", value=_after_cost(report),
                    inline=False)
    embed.add_field(name="🎚️ Is its confidence honest?", value=_confidence(report),
                    inline=False)
    reason = why(report)
    if reason:
        embed.add_field(name="💡 Why it's ahead or behind", value=reason, inline=False)
    conditions = _conditions(report)
    if conditions:
        embed.add_field(name="🌦️ Calm vs wild markets", value=conditions, inline=False)
    embed.set_footer(text="Research only. No real trades. · A test model never trades "
                          "and takes over only after the registry qualifies it in a "
                          "scope — see the qualification checks above.")
    return embed
