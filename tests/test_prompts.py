"""Prompts called through a real in-memory MCP session (issue #14).

`prompts/get` always sends arguments as `dict[str, str]`, so these tests pass
strings exactly as a real MCP client would, against a fake PokeAPI.
"""

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from mcp.client.client import Client

from src.models.pokemon_models import Pokemon
from src.server.mcp_server import _split_csv, app, pokemon_client

from .test_apps import make_pokemon

SIX = ["gengar", "mewtwo", "dragonite", "lapras", "snorlax", "alakazam"]


class FakePokeAPI:
    """Records every Pokemon name requested and returns a stub for it."""

    def __init__(self) -> None:
        self.requested: list[str] = []

    async def get_pokemon(self, identifier: str) -> Pokemon:
        self.requested.append(identifier)
        return make_pokemon(
            len(self.requested), identifier, ["ghost"], [60, 65, 60, 130, 75, 110]
        )


@pytest.fixture
def fake() -> Iterator[FakePokeAPI]:
    """Fake PokeAPI and no Redis, so the server lifespan stays offline."""
    api = FakePokeAPI()
    with (
        patch("src.server.mcp_server.init_redis_cache", AsyncMock()),
        patch("src.server.mcp_server.close_redis_cache", AsyncMock()),
        patch.object(pokemon_client, "get_pokemon", AsyncMock(wraps=api.get_pokemon)),
        patch.object(
            pokemon_client,
            "get_pokemon_species",
            AsyncMock(side_effect=RuntimeError("no species in tests")),
        ),
    ):
        yield api


async def prompt_text(name: str, args: dict[str, str]) -> str:
    """`prompts/get` through an in-memory MCP session; MCPError propagates."""
    async with Client(app) as client:
        result = await client.get_prompt(name, args)
    return "\n".join(m.content.text for m in result.messages)  # type: ignore[union-attr]


# --- _split_csv ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, []),
        ("", []),
        ("gengar", ["gengar"]),
        ("gengar,mewtwo,dragonite", ["gengar", "mewtwo", "dragonite"]),
        (" gengar , mewtwo ,, ", ["gengar", "mewtwo"]),
        ('["gengar","mewtwo","dragonite"]', ["gengar", "mewtwo", "dragonite"]),
        ("['pikachu']", ["pikachu"]),
        ("sin legendarios", ["sin legendarios"]),
    ],
)
def test_split_csv(raw: str | None, expected: list[str]) -> None:
    assert _split_csv(raw) == expected


# --- battle/team-preview ------------------------------------------------------


async def test_team_preview_three_names(fake) -> None:
    text = await prompt_text("battle/team-preview", {"team": "gengar,mewtwo,dragonite"})
    assert fake.requested == ["gengar", "mewtwo", "dragonite"]
    for name in ("gengar", "mewtwo", "dragonite"):
        assert name in text


async def test_team_preview_caps_at_six(fake) -> None:
    text = await prompt_text(
        "battle/team-preview", {"team": ",".join([*SIX, "pikachu", "onix"])}
    )
    assert fake.requested == SIX
    assert "pikachu" not in text
    assert "onix" not in text


async def test_team_preview_cleans_spaces_and_empty_items(fake) -> None:
    await prompt_text("battle/team-preview", {"team": " gengar , mewtwo ,, "})
    assert fake.requested == ["gengar", "mewtwo"]


async def test_team_preview_acceptance_six_names(fake) -> None:
    text = await prompt_text("battle/team-preview", {"team": ",".join(SIX)})
    assert fake.requested == SIX
    for name in SIX:
        assert name in text


async def test_team_preview_focus_areas(fake) -> None:
    text = await prompt_text(
        "battle/team-preview",
        {"team": "gengar", "focus_areas": "offense, synergy"},
    )
    assert "Analysis Focus Areas: offense, synergy" in text


# --- battle/strategy ----------------------------------------------------------


async def test_battle_strategy_both_teams(fake) -> None:
    text = await prompt_text(
        "battle/strategy",
        {"user_team": "pikachu,charizard", "opponent_team": "gengar, mewtwo"},
    )
    assert fake.requested == ["pikachu", "charizard", "gengar", "mewtwo"]
    for name in ("pikachu", "charizard", "gengar", "mewtwo"):
        assert name in text


# --- educational --------------------------------------------------------------


async def test_team_building_restrictions(fake) -> None:
    text = await prompt_text(
        "educational/team-building", {"restrictions": "sin legendarios"}
    )
    assert "Restrictions: sin legendarios" in text


async def test_type_effectiveness_defending_types(fake) -> None:
    text = await prompt_text(
        "educational/type-effectiveness", {"defending_types": "water,grass"}
    )
    assert "Consider defending types: Water, Grass" in text


# --- every row of the issue #14 reproduction table ----------------------------


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("battle/matchup-analysis", {"pokemon1": "pikachu", "pokemon2": "charizard"}),
        ("educational/pokemon-analysis", {"pokemon_name": "pikachu"}),
        ("educational/team-building", {"theme": "balanced"}),
        ("educational/team-building", {"restrictions": "sin legendarios"}),
        ("educational/type-effectiveness", {"attacking_type": "fire"}),
        ("educational/type-effectiveness", {"defending_types": "water"}),
        ("battle/team-preview", {"team": "gengar"}),
        ("battle/team-preview", {"team": "gengar,mewtwo,dragonite"}),
        ("battle/team-preview", {"team": '["gengar","mewtwo","dragonite"]'}),
        ("battle/strategy", {"user_team": "pikachu,charizard,bulbasaur"}),
        ("battle/strategy", {"user_team": '["pikachu"]'}),
    ],
)
async def test_issue_table_rows(fake, name: str, args: dict[str, str]) -> None:
    text = await prompt_text(name, args)  # MCPError would raise here
    assert text
    assert "❌" not in text


# --- prompts/list must not change ---------------------------------------------

EXPECTED_PROMPT_ARGS = {
    "educational/pokemon-analysis": [
        ("pokemon_name", True),
        ("analysis_type", False),
        ("user_level", False),
    ],
    "educational/team-building": [
        ("theme", False),
        ("format", False),
        ("restrictions", False),
    ],
    "educational/type-effectiveness": [
        ("scenario", False),
        ("attacking_type", False),
        ("defending_types", False),
    ],
    "battle/strategy": [
        ("user_team", True),
        ("opponent_team", False),
        ("battle_format", False),
        ("strategy_focus", False),
    ],
    "battle/matchup-analysis": [
        ("pokemon1", True),
        ("pokemon2", True),
        ("scenario", False),
        ("environment", False),
    ],
    "battle/team-preview": [
        ("team", True),
        ("analysis_depth", False),
        ("focus_areas", False),
    ],
}


async def test_list_prompts_arguments_unchanged(fake) -> None:
    async with Client(app) as client:
        result = await client.list_prompts()
    actual = {
        p.name: [(a.name, bool(a.required)) for a in (p.arguments or [])]
        for p in result.prompts
    }
    assert actual == EXPECTED_PROMPT_ARGS
