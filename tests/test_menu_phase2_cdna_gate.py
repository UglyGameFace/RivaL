"""Phase 2 / B2: CDNA owner check must not lock out team-app owners.

Before the fix, verify_cdna_owner compared application_info().owner.id
directly; for a team-owned application that owner is the team, so the
verified owner was told "Only the verified application owner may use
personal CDNA data" on their own menu. The check now goes through the
client's OwnerGate when one is attached (the API-limits pattern), and
the application-info fallback accepts owning-team members.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from parlay_bot.discord_app.cdna_ui import verify_cdna_owner


def _interaction(*, user_id: int, client) -> SimpleNamespace:
    return SimpleNamespace(user=SimpleNamespace(id=user_id), client=client)


@pytest.mark.asyncio
async def test_team_member_owner_passes_via_application_info():
    app = SimpleNamespace(
        owner=SimpleNamespace(id=555),  # the team itself, not the person
        team=SimpleNamespace(members=(
            SimpleNamespace(user=SimpleNamespace(id=42)),
            SimpleNamespace(user=SimpleNamespace(id=9)),
        )),
    )
    client = SimpleNamespace(application_info=AsyncMock(return_value=app))
    interaction = _interaction(user_id=9, client=client)
    assert await verify_cdna_owner(interaction, 9) is True


@pytest.mark.asyncio
async def test_non_member_still_blocked_via_application_info():
    app = SimpleNamespace(
        owner=SimpleNamespace(id=555),
        team=SimpleNamespace(members=(
            SimpleNamespace(user=SimpleNamespace(id=42)),
        )),
    )
    client = SimpleNamespace(application_info=AsyncMock(return_value=app))
    interaction = _interaction(user_id=9, client=client)
    assert await verify_cdna_owner(interaction, 9) is False


@pytest.mark.asyncio
async def test_owner_gate_decides_when_attached():
    gate = SimpleNamespace(allows=AsyncMock(return_value=True))
    client = SimpleNamespace(
        owner_gate=gate,
        application_info=AsyncMock(
            return_value=SimpleNamespace(owner=SimpleNamespace(id=99))),
    )
    interaction = _interaction(user_id=9, client=client)
    assert await verify_cdna_owner(interaction, 9) is True
    gate.allows.assert_awaited_once()
    client.application_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_gate_denial_is_final():
    gate = SimpleNamespace(allows=AsyncMock(return_value=False))
    client = SimpleNamespace(
        owner_gate=gate,
        application_info=AsyncMock(
            return_value=SimpleNamespace(owner=SimpleNamespace(id=9))),
    )
    interaction = _interaction(user_id=9, client=client)
    assert await verify_cdna_owner(interaction, 9) is False


@pytest.mark.asyncio
async def test_other_user_never_reaches_the_gate():
    gate = SimpleNamespace(allows=AsyncMock(return_value=True))
    client = SimpleNamespace(owner_gate=gate,
                             application_info=AsyncMock())
    interaction = _interaction(user_id=7, client=client)
    assert await verify_cdna_owner(interaction, 9) is False
    gate.allows.assert_not_awaited()
    client.application_info.assert_not_awaited()
