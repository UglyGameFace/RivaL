"""Phase 2 / B1: Model evidence league picker must offer leagues that
actually have collected results.

Before the fix, the league option was bare free text with no
autocomplete: the documented examples (EPL/NBA) could be rejected by
Discord or silently match nothing, and there was no way to discover
which leagues were collected. Choices now come from
rival_sport_results itself, with finalized-game counts, filtered by
the sport already picked.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from parlay_bot.research.sports_results import SportsResultStore
from parlay_bot.storage.hot import SQLiteHotStore


def _insert(store: SportsResultStore, *, sport: str, league: str,
            count: int, prefix: str) -> None:
    store.initialize()
    with store.store.connect() as conn:
        for i in range(count):
            conn.execute(
                """INSERT INTO rival_sport_results (
                   event_id, provider, sport, league, home_id, away_id,
                   home_score, away_score, started_at, first_observed_at,
                   digest) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (f"{prefix}-{i}", "sportsgameodds", sport, league,
                 "home", "away", 2, 1, "2026-10-01T00:00:00+00:00",
                 "2026-10-01T01:00:00+00:00", f"digest-{prefix}-{i}"),
            )


def _store(tmp_path) -> SportsResultStore:
    return SportsResultStore(SQLiteHotStore(tmp_path / "sports.sqlite"))


def test_leagues_with_counts_lists_only_stored_leagues(tmp_path):
    store = _store(tmp_path)
    _insert(store, sport="SOCCER", league="EPL", count=3, prefix="epl")
    _insert(store, sport="SOCCER", league="LALIGA", count=1, prefix="liga")
    _insert(store, sport="BASKETBALL", league="NBA", count=2, prefix="nba")
    assert store.leagues_with_counts(sport="SOCCER") == [
        ("SOCCER", "EPL", 3), ("SOCCER", "LALIGA", 1),
    ]
    assert store.leagues_with_counts(sport="BASKETBALL") == [
        ("BASKETBALL", "NBA", 2),
    ]
    assert store.leagues_with_counts(sport="TENNIS") == []
    assert len(store.leagues_with_counts()) == 3


def test_stored_league_reaches_the_evidence_evaluation(tmp_path):
    store = _store(tmp_path)
    _insert(store, sport="SOCCER", league="EPL", count=3, prefix="epl")
    evidence = store.evaluate(sport="SOCCER", league="EPL")
    assert evidence.league == "EPL"
    assert evidence.train_events == 3


def _find_command(node, name: str):
    children = (node.get_commands() if hasattr(node, "get_commands")
                else getattr(node, "commands", []))
    for command in children:
        if command.name == name:
            return command
        found = _find_command(command, name)
        if found is not None:
            return found
    return None


@pytest.mark.asyncio
async def test_sports_command_autocomplete_offers_stored_leagues(tmp_path):
    from parlay_bot.config import Settings
    from parlay_bot.discord_app.bot import RivalDiscordClient

    settings = Settings(
        _env_file=None,
        rival_storage_backend="sqlite",
        rival_db_path=str(tmp_path / "rival.sqlite"),
        discord_token="test-token",
        sportsgameodds_api_key="test-key",
        rival_sports_background_enabled=True,
        rival_current_leagues="NBA,NFL",
        rival_current_bookmakers="draftkings,fanduel",
    )
    client = RivalDiscordClient(settings)
    try:
        assert client.sports_results is not None
        _insert(client.sports_results, sport="SOCCER", league="EPL",
                count=3, prefix="epl")
        _insert(client.sports_results, sport="BASKETBALL", league="NBA",
                count=2, prefix="nba")
        command = _find_command(client.tree, "sports")
        assert command is not None
        callback = command._params["league"].autocomplete
        assert callback is not None

        interaction = SimpleNamespace(
            namespace=SimpleNamespace(sport="SOCCER"))
        choices = await callback(interaction, "")
        assert [(c.name, c.value) for c in choices] == [
            ("EPL · 3 finalized games", "EPL"),
        ]
        interaction.namespace.sport = "BASKETBALL"
        choices = await callback(interaction, "")
        assert [c.value for c in choices] == ["NBA"]
        # Typing filters against the stored IDs.
        interaction.namespace.sport = "SOCCER"
        choices = await callback(interaction, "ep")
        assert [c.value for c in choices] == ["EPL"]
        choices = await callback(interaction, "zzz")
        assert choices == []
    finally:
        if client.current_provider is not None:
            await client.current_provider.aclose()
        await client.zip_resolver.aclose()
