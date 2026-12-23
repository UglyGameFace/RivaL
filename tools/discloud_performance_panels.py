"""Read-only acceptance of the deployed Discord renderer; never sends a message."""
from __future__ import annotations

import base64
import gzip
import hashlib
import inspect
import json
import os
from pathlib import Path
from urllib import parse, request

MARKER = "RIVAL_PERFORMANCE_PANELS="
FILES = tuple("src/parlay_bot/discord_app/" + name + ".py"
              for name in ("home", "performance_panels", "xmarket_status"))
WORKBENCH_FIELD = "Replay workbench"
# The only failure text the runner may ever print verbatim: fixed strings
# raised by this module's own checks. Remote output, SQL, and payload
# content are never echoed — anything else prints as its type name only.
ASSERTION_MESSAGES = (
    "BTC renderer lifecycle unavailable",
    "XMarket lifecycle unavailable",
    "missing or ambiguous panel receipt",
    "unverified renderer source or probe contract",
    "XMarket display present in rendered Models view",
    "unknown scope",
    "invalid lifecycle counts",
    "incomplete lifecycle read",
)


def _display_text(embeds) -> str:
    """The rendered text the XMarket-display absence check scans.

    Every part counts — descriptions and every field name and value —
    except the Replay workbench field. That field is the grading record:
    its candidate names are data (one graded candidate is literally named
    "XMarket fit"), not the XMarket lifecycle display the owner had
    removed from this view (2026-12-09). The lifecycle display renders as
    its own field built from the lifecycle read, never inside the
    workbench record, so excluding that one field cannot hide it — and
    the 12 recorded lifecycle scopes checked below independently prove
    the read itself still happens.
    """
    parts = []
    for embed in embeds:
        parts.append(embed.description or "")
        for field in embed.fields:
            if field.name == WORKBENCH_FIELD:
                continue
            parts.append(f"{field.name}\n{field.value}")
    return "\n".join(parts)


def _recent_twap_assets(store):
    """Count recently recorded PolyBolt assets without opening a second feed."""
    from datetime import UTC, datetime, timedelta

    from parlay_bot.storage.query_scope import statement_timeout

    now = datetime.now(UTC)
    bounds = ((now - timedelta(seconds=120)).isoformat(), now.isoformat())
    # The recorder writes UTC source timestamps. Restrict both index prefixes
    # and the timestamp range, and never read prices or account details.
    try:
        with statement_timeout(2_000), store.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(DISTINCT asset) AS recent FROM rival_settlement_index_ticks"
                " WHERE venue='polymarket' AND asset IN ('BTC','ETH','SOL','XRP')"
                " AND source_at BETWEEN ? AND ? AND received_at BETWEEN ? AND ?",
                (*bounds, *bounds),
            ).fetchone()
            return row["recent"]
    except Exception:  # noqa: BLE001 - missing recorder or timeout is unknown, never zero
        return None


def host_report():
    import asyncio
    import hashlib
    from pathlib import Path
    from types import SimpleNamespace

    from parlay_bot.config import Settings
    from parlay_bot.discord_app.home import GuidedHome, _cached_page_read, _xmarket_record
    from parlay_bot.discord_app.xmarket_status import read
    from parlay_bot.perpetuals.market_store import PerpetualMarketStore
    from parlay_bot.perpetuals.polymarket_learning import PolymarketOutcomeLearner
    from parlay_bot.storage.hot import PostgresHotStore
    from parlay_bot.storage.query_scope import statement_timeout

    settings = Settings()
    store = PostgresHotStore(settings.rival_database_url.get_secret_value(), read_only=True)
    market = PerpetualMarketStore(store)
    # Existing production schemas only; readers must not attempt startup DDL.
    market._forward_schema_ready = True
    learner = PolymarketOutcomeLearner(store)
    learner._initialized = True
    output = {"read_only": True, "sends_discord_messages": False, "proves_edge": False}

    async def render():
        dummy = SimpleNamespace()
        panels = {}
        btc_lifecycle = None
        # The XMarket display was removed from Models (owner-approved,
        # 2026-12-09): the probe renders that view and proves no
        # XMarket text survives in it, while the lifecycle read itself
        # (below) still has to come back recorded for every asset.
        for section, horizon in (("models", 15),):
            home = GuidedHome(owner_id=1, location=dummy, builder=dummy, collector=None,
                market=market, targets=dummy, paper=dummy, quotes=dummy, profit=None,
                polymarket_status=lambda a, h: learner.summary(asset=a, horizon=h))
            home.navigate("performance")
            home.performance_section, home.horizon = section, horizon
            try:
                embeds = await home.render_embeds()
                lifecycle = _cached_page_read(_xmarket_record, market, "BTC", 0,
                                               max_age_seconds=60)
                btc_lifecycle = lifecycle
                text = _display_text(embeds)
                panels[section] = {
                    "embeds": len(embeds), "characters": sum(map(len, embeds)),
                    "xmarket_absent": "xmarket" not in text.lower(),
                }
            finally:
                home.stop()
        return panels, btc_lifecycle

    try:
        output["twap_assets_120s"] = _recent_twap_assets(store)
        files = tuple("src/parlay_bot/discord_app/" + name + ".py"
                      for name in ("home", "performance_panels", "xmarket_status"))
        output["source_sha256"] = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
                                    for p in files}
        with statement_timeout(8_000):
            # Render the real Discord views first. Their own 60-second
            # lifecycle cache already contains a fresh BTC read; re-querying
            # BTC before rendering needlessly doubles the acceptance workload.
            output["panels"], btc = asyncio.run(render())
            if not isinstance(btc, dict) or btc.get("status") != "recorded":
                # Name the failed check in the receipt itself: a raise
                # here never reaches the runner, which would otherwise
                # report only a missing receipt.
                output["probe_assertion"] = "BTC renderer lifecycle unavailable"
                return output
            output["scopes"] = [
                {"asset": "BTC", **scope} for scope in btc.get("scopes", [])
            ]
            # The three other assets have independent read-only queries;
            # concurrent source observations avoid multiplying the worst-case
            # remote-console wall time. asyncio.to_thread propagates the
            # existing statement_timeout context without relaxing its bound.
            async def other_assets():
                return await asyncio.gather(*(
                    asyncio.to_thread(read, store, asset=asset)
                    for asset in ("ETH", "SOL", "XRP")
                ))

            for asset, result in zip(
                    ("ETH", "SOL", "XRP"), asyncio.run(other_assets())):
                if not isinstance(result, dict) or result.get("status") != "recorded":
                    output["probe_assertion"] = "XMarket lifecycle unavailable"
                    return output
                output["scopes"].extend(
                    {"asset": asset, **scope} for scope in result.get("scopes", [])
                )
        return output
    finally:
        store.close()


def checked_report(stdout: str, expected: dict) -> dict:
    """Accept exact source and real rendered views; print only allowlisted aggregates."""
    lines = [line[len(MARKER):] for line in stdout.splitlines() if line.startswith(MARKER)]
    if len(lines) != 1:
        raise ValueError("missing or ambiguous panel receipt")
    report = json.loads(lines[0])
    if (report.get("source_sha256") != expected or report.get("read_only") is not True
            or report.get("sends_discord_messages") is not False
            or report.get("proves_edge") is not False):
        raise ValueError("unverified renderer source or probe contract")
    assertion = report.get("probe_assertion")
    if assertion is not None:
        # The in-container probe named its own failed check; only this
        # module's fixed strings are honoured, never remote text.
        if assertion in ASSERTION_MESSAGES:
            raise ValueError(assertion)
        raise ValueError("unverified renderer source or probe contract")
    panels = report["panels"]
    for key in ("models",):
        part = panels[key]
        if (part["embeds"] != 1 or not 0 < part["characters"] <= 5900
                or part["xmarket_absent"] is not True):
            raise ValueError("XMarket display present in rendered Models view")
    scopes = []
    for scope in report["scopes"]:
        asset, horizon = scope["asset"], scope["horizon_minutes"]
        if asset not in ("BTC", "ETH", "SOL", "XRP") or horizon not in (5, 15, 60):
            raise ValueError("unknown scope")
        counts = {k: scope[k] for k in ("usable_imports", "issued_24h", "settled_24h")}
        if any(type(v) is not int or v < 0 for v in counts.values()):
            raise ValueError("invalid lifecycle counts")
        scopes.append({"asset": asset, "horizon_minutes": horizon, **counts})
    if len({(s["asset"], s["horizon_minutes"]) for s in scopes}) != 12:
        raise ValueError("incomplete lifecycle read")
    recent = report.get("twap_assets_120s")
    if recent is not None and (type(recent) is not int or not 0 <= recent <= 4):
        raise ValueError("invalid TWAP count")
    return {"read_only": True, "proves_edge": False, "scopes": scopes,
            "twap_assets_120s": recent,
            "panels": {k: {n: panels[k][n] for n in (
                "embeds", "characters", "xmarket_absent")}
                for k in ("models",)}}


def main() -> int:
    token, app_id = os.environ.get("DISCLOUD_TOKEN"), os.environ.get("DISCLOUD_APP_ID")
    if not token or not app_id:
        print("Performance renderer acceptance credentials unavailable")
        return 1
    root = Path(__file__).resolve().parents[1]
    expected = {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in FILES}
    program = ("import json\n" + f"WORKBENCH_FIELD = {WORKBENCH_FIELD!r}\n"
               + inspect.getsource(_display_text) + "\n"
               + inspect.getsource(_recent_twap_assets) + "\n"
               + inspect.getsource(host_report)) + (
        f"\nprint({MARKER!r}+json.dumps(host_report()))\n")
    encoded = base64.b64encode(gzip.compress(program.encode())).decode()
    command = ("python -c \"import base64,gzip,sys;sys.path.insert(0,'src');"
               f"exec(gzip.decompress(base64.b64decode('{encoded}')))\"")
    try:
        req = request.Request("https://api.discloud.app/v2/app/"
            + parse.quote(app_id, safe="") + "/console",
            data=json.dumps({"command": command}).encode(),
            headers={"api-token": token, "Content-Type": "application/json"}, method="PUT")
        with request.urlopen(req, timeout=110) as response:
            shell = json.load(response).get("apps", {}).get("shell", {})
        result = checked_report(shell.get("stdout", ""), expected)
    except Exception as exc:  # noqa: BLE001 - never echo API errors, SQL, or credentials
        if isinstance(exc, ValueError) and str(exc) in ASSERTION_MESSAGES:
            # One of this module's own fixed assertion strings: naming it
            # makes the failure diagnosable from the log alone.
            print("Performance renderer acceptance failed:", str(exc))
        else:
            print("Performance renderer acceptance unavailable:", type(exc).__name__)
        return 1
    print("Deployed performance panel receipt:", json.dumps(result, sort_keys=True))
    print("Rendered deployed files in a read-only probe; no Discord message was sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
