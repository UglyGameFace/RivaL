"""Read-only, source-exact progress toward prospective model proof.

The authoritative family evaluator persists its 30-day verdict separately.
This screen only reads that verdict; it cannot promote, train, settle or
reconstruct missing quotes from historical candles.
"""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

from parlay_bot.discord_app.embed_text import fit_embed_field_value
from parlay_bot.perpetuals.family_governance import (
    FRESH_FOR,
    MIN_COVERAGE,
    MIN_DAYS,
    MIN_TRADES,
    MIN_WINDOWS,
    valid_records_ok,
)


def _finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _candidate_summary(name: str, row: dict, *, selected: bool) -> dict:
    """Do not turn a stale/corrupt saved summary into a passing model."""
    if row.get("input_complete", True) is not True:
        return {"name": name, "valid": False, "reason": "Evaluation input is incomplete"}
    try:
        targets = int(row["targets"])
        days = int(row["days"])
        eligible = int(row["eligible_quotes"])
        closed = int(row["closed_quotes"])
        trades = int(row["challenger_trades"])
        invalid = int(row["invalid_rows"])
        missing = int(row.get("missing_quote_windows", eligible - closed))
        duplicate_targets = int(row.get("duplicate_target_rows", 0))
        coverage = _finite(row["quote_coverage"])
        severe = row["cost_proof"]["severe"]
        conservative = row["cost_proof"]["conservative"]
        gain = _finite(row["forward_gain"])
        calibrated = row["calibration_status"] == "research_screen_passed"
        if (min(targets, days, eligible, closed, trades, invalid,
                missing, duplicate_targets) < 0
                or coverage is None or not 0 <= coverage <= 1
                or eligible < closed or closed < trades
                or missing != eligible - closed
                or abs(coverage - (closed / eligible if eligible else 0)) > 1e-7
                or not isinstance(row["qualified"], bool)):
            raise ValueError("invalid saved proof counters")
        severe_ok = bool(severe["qualified"]) and (
            _finite(severe["candidate_net_lower_bps"]) is not None
            and _finite(severe["candidate_net_lower_bps"]) > 0
            and _finite(severe["paired_lower_bps"]) is not None
            and _finite(severe["paired_lower_bps"]) > 0
        )
        conservative_ok = bool(conservative["qualified"])
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return {"name": name, "valid": False, "reason": "Stored evidence is invalid"}
    checks = {
        "future_outcomes": targets >= MIN_WINDOWS and days >= MIN_DAYS,
        "beats_baselines": gain is not None and gain > 0 and calibrated,
        "quote_coverage": (
            eligible >= MIN_WINDOWS and closed >= MIN_WINDOWS
            and coverage >= MIN_COVERAGE and trades >= MIN_TRADES
        ),
        "after_cost_paper": severe_ok and conservative_ok,
        # Mirror the gate's leg exactly (policy audit decision 3): a
        # rate over scored targets, never a stricter zero-tolerance
        # re-check that would contradict the authoritative verdict.
        "valid_records": valid_records_ok(invalid, targets),
    }
    qualified = selected and row["qualified"] and all(checks.values())
    return {
        "name": name, "valid": True, "targets": targets, "days": days,
        "eligible_quotes": eligible, "closed_quotes": closed,
        "quote_coverage": coverage, "trades": trades, "gain": gain,
        # Step 4.5: the market/champion headline gains ride alongside the
        # legacy gain (which the checks above still read — the gate's own
        # saved verdicts are never reinterpreted here). Absent on evidence
        # written before Step 4.5, and None where the reference does not
        # exist for the slot.
        "market_gain": _finite(row.get("market_gain")),
        "champion_gain": _finite(row.get("champion_gain")),
        "champion_family": row.get("champion_family"),
        "calibrated": calibrated, "invalid_rows": invalid,
        "severe_ok": severe_ok, "conservative_ok": conservative_ok,
        "missing_quote_windows": missing,
        "duplicate_target_rows": duplicate_targets,
        "severe_lower_bps": _finite(severe["candidate_net_lower_bps"]),
        "checks": checks, "qualified_paper": qualified,
    }


def scope_gate_summary(name: str, row: dict, *, selected: bool) -> dict:
    """One family's saved per-scope evaluation, validated for display.

    The public entry to :func:`_candidate_summary` for screens outside the
    proof card (the model card's gate legs). It reads the gate's own saved
    outputs only — it never recomputes a leg, a threshold, or a verdict.
    """
    return _candidate_summary(name, row, selected=selected)


def proof_progress(store, *, asset: str, venue: str,
                   now: datetime | None = None) -> dict:
    """Report latest recorded exact-source promotion evaluations, fail closed."""
    if asset not in ("BTC", "ETH", "SOL", "XRP") or not venue:
        raise ValueError("unsupported proof scope")
    stamp = now or datetime.now(UTC)
    if stamp.utcoffset() is None:
        raise ValueError("proof clock requires timezone")
    stamp = stamp.astimezone(UTC)
    try:
        with store.connect() as conn:
            rows = conn.execute(
                """SELECT venue,contract,quote,horizon_minutes,evaluated_at,
                          selected_family,status,evidence_json
                   FROM rival_family_promotion
                   WHERE asset=? AND venue=?
                   ORDER BY evaluated_at DESC LIMIT 60""",
                (asset, venue),
            ).fetchall()
    except Exception:  # noqa: BLE001 - optional table may not exist on old hosts
        return {"status": "unavailable", "evaluations": [],
                "reason": "No readable model-proof evaluation table"}
    evaluations = []
    horizons = set()
    for record in rows:
        horizon = int(record["horizon_minutes"])
        if horizon in horizons or horizon not in (5, 15, 60):
            continue
        horizons.add(horizon)
        try:
            evaluated = datetime.fromisoformat(str(record["evaluated_at"]))
            if evaluated.utcoffset() is None:
                raise ValueError("unverified timestamp")
            age = stamp - evaluated.astimezone(UTC)
            current = timedelta(0) <= age <= FRESH_FOR
            evidence = json.loads(record["evidence_json"])
            if not isinstance(evidence, dict):
                raise TypeError("invalid evidence document")
            selected_name = str(record["selected_family"] or "")
            candidates = [
                _candidate_summary(
                    str(name), value,
                    selected=(current and record["status"] == "promoted_paper"
                              and selected_name == name),
                )
                for name, value in evidence.items()
                if isinstance(value, dict)
            ]
            candidates.sort(
                key=lambda x: (
                    not x.get("qualified_paper", False),
                    -x.get("targets", 0), -x.get("days", 0), x["name"],
                )
            )
            candidate = candidates[0] if candidates else None
            # Preserve the familiar best-candidate card, but also expose the
            # XMarket candidate's OWN stored source-exact governance evidence.
            # It may have fewer target days than another family, so the
            # best-candidate ranking must not conceal its quote/after-cost gap.
            # Reuse the already validated saved proof; no second SQL read,
            # re-evaluation, price reconstruction, or promotion side effects.
            xmarket = next(
                (item for item in candidates if item["name"] == "xmarket_v1"),
                None,
            )
            if candidate is None:
                reason = "No eligible challenger evaluated"
            elif not candidate["valid"]:
                reason = "Saved evaluation is invalid"
            elif not current:
                reason = "Evaluation expired or timestamp is invalid"
            elif candidate["qualified_paper"]:
                reason = "Source-exact practice-only research proof passed"
            else:
                missing = [label.replace("_", " ") for label, ok
                           in candidate["checks"].items() if not ok]
                reason = "Still missing: " + (", ".join(missing) or "approval")
            evaluations.append({
                "horizon": horizon, "venue": str(record["venue"]),
                "contract": str(record["contract"]), "quote": str(record["quote"]),
                "evaluated_at": evaluated.astimezone(UTC).isoformat(),
                "age_seconds": int(age.total_seconds()),
                "fresh": current, "candidate": candidate, "reason": reason,
                "paper_qualified": bool(candidate and candidate.get("qualified_paper")),
                "promotion_status": str(record["status"]),
                "xmarket_v1": xmarket,
            })
        except (ValueError, TypeError, KeyError, OverflowError):
            evaluations.append({
                "horizon": horizon, "venue": venue, "fresh": False,
                "candidate": None, "reason": "Evaluation evidence cannot be verified",
                "paper_qualified": False,
            })
    evaluations.sort(key=lambda x: x["horizon"])
    return {
        "status": "recorded" if evaluations else "no_evaluations",
        "evaluations": evaluations,
        "reason": ("Exact-source forward evaluations" if evaluations else
                   "No source-specific model qualification has been recorded"),
    }


_CHECK_LABELS = (
    ("future_outcomes", "outcomes"),
    ("beats_baselines", "baselines"),
    ("quote_coverage", "quotes"),
    ("after_cost_paper", "cost"),
    ("valid_records", "records"),
)


def proof_progress_text(proof: dict) -> str:
    """One short verdict line per evaluation; never imply execution profits.

    Each line shows five proof checks as ✓/✗. When quotes fail, show
    the actual ratio AND minimum counts (eligible, completed, trades),
    plus missing/duplicate observations. Thus 100% raw coverage cannot
    be mistaken for full quote qualification. The paper-cost footer
    stays: cost tests are assumed fees, real fills are NOT verified.
    """
    if not proof["evaluations"]:
        return (proof["reason"] + ". RivaL needs new, genuinely future results; "
                "archived candles cannot substitute for them.")
    lines = []
    for evidence in proof["evaluations"]:
        candidate = evidence.get("candidate")
        horizon = evidence["horizon"]
        scope = f"**{horizon}m · {evidence['venue']}/{evidence['contract']}**"
        if not candidate or not candidate.get("valid"):
            lines.append(f"{scope} {evidence['reason']}")
            continue
        if not evidence.get("fresh", True):
            # Stale verdicts never read as a pass: the reason says
            # expired, even when the saved checks still pass.
            lines.append(f"{scope} {evidence['reason']}")
            continue
        checks = candidate["checks"]
        parts = []
        for key, label in _CHECK_LABELS:
            part = f"{label} {'✓' if checks.get(key) else '✗'}"
            if key == "quote_coverage" and not checks.get(key):
                # A 100% ratio can still mean only 3/150 paired exits.
                # Expose each independent gate rather than labeling the
                # whole conjunction "coverage" without an explanation.
                coverage = candidate["quote_coverage"]
                reasons = [f"{coverage:.1%} coverage"]
                for field, label, minimum in (
                    ("eligible_quotes", "eligible", MIN_WINDOWS),
                    ("closed_quotes", "closed", MIN_WINDOWS),
                    ("trades", "trades", MIN_TRADES),
                ):
                    value = candidate[field]
                    if value < minimum:
                        reasons.append(f"{value}/{minimum} {label}")
                for field, label in (
                    ("missing_quote_windows", "missing"),
                    ("duplicate_target_rows", "dup"),
                ):
                    value = candidate.get(field)
                    if isinstance(value, int) and value > 0:
                        reasons.append(f"{value} {label}")
                part += f" ({', '.join(reasons)})"
            parts.append(part)
        lines.append(f"{scope} {candidate['name']}: " + " · ".join(parts))
    return fit_embed_field_value(
        "\n".join(lines) + "\nPaper cost tests use assumed fees/slippage/funding; "
        "real fills and real profitability are NOT verified."
    )
