"""MCP server implementation using MCPServer (MCP Python SDK v2)."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.prompts.base import Message, UserMessage
from mcp.types import CallToolResult, GetPromptResult, TextContent
from pydantic import Field

from .. import __version__
from ..cache.redis_cache import close_redis_cache, init_redis_cache
from ..clients.pokeapi_client import PokemonAPIClient, set_pokemon_client
from ..config.logging import get_logger, setup_logging
from ..config.settings import get_settings
from ..models.response_models import ToolResult
from ..prompts.battle_prompts import BattlePromptManager
from ..prompts.educational_prompts import EducationalPromptManager
from ..resources.pokemon_resources import PokemonResourceManager
from ..tools.pokemon_tools import (
    COMPARE_MAX_POKEMON,
    COMPARE_MIN_POKEMON,
    POKEMON_TOOLS,
    TEAM_MAX_SIZE,
    TEAM_MIN_SIZE,
)
from ..widgets import (
    CARD_URI,
    EVOLUTION_URI,
    SEARCH_URI,
    STATS_URI,
    TEAM_URI,
    TYPES_URI,
    register_widgets,
)

# Setup logging
setup_logging()
logger = get_logger(__name__)

settings = get_settings()

# Initialize clients and managers (http client started in lifespan)
pokemon_client = PokemonAPIClient()
resource_manager = PokemonResourceManager(pokemon_client)
educational_prompts = EducationalPromptManager(pokemon_client)
battle_prompts = BattlePromptManager(pokemon_client)


@asynccontextmanager
async def lifespan(server: MCPServer) -> AsyncGenerator[None, None]:
    """Manage server lifecycle: start and close the HTTP client and Redis cache."""
    logger.info("[SERVER] Startup")
    await pokemon_client.start()
    set_pokemon_client(pokemon_client)  # share instance with tools
    await init_redis_cache(settings)
    try:
        yield
    finally:
        logger.info("[SERVER] Shutdown")
        set_pokemon_client(None)
        await close_redis_cache()
        await pokemon_client.close()


# MCP Apps: tools bound to a `ui://` widget still return LLM-facing text, plus a
# `structuredContent` payload the host hands to the widget.
apps = Apps()
register_widgets(apps)


def _call_tool_result(result: ToolResult) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=str(c["text"])) for c in result.content],
        structured_content=result.structured_content,
        is_error=result.is_error,
    )


def _tool_error(tool: str, e: Exception) -> CallToolResult:
    logger.error(f"[TOOL] {tool} error", error=str(e))
    return CallToolResult(
        content=[TextContent(type="text", text=f"❌ Error: {str(e)}")], is_error=True
    )


def _prompt_messages(result: GetPromptResult) -> list[Message]:
    return [Message(m.content, role=m.role) for m in result.messages]


# MCP `prompts/get` only carries string arguments, so list-like prompt arguments
# are declared `str` and split here: "gengar, mewtwo ," -> ["gengar", "mewtwo"].
# Brackets and quotes around items are dropped too, so a JSON-style list
# ('["gengar","mewtwo"]') also works.
PROMPT_TEAM_MAX = 6
_CSV_ITEM_STRIP = " \t\n[]\"'"


def _split_csv(value: str | None) -> list[str]:
    """Split a comma-separated prompt argument into clean, non-empty items."""
    if not value:
        return []
    items = (part.strip(_CSV_ITEM_STRIP) for part in value.split(","))
    return [item for item in items if item]


# UI-bound tools must be declared before MCPServer consumes the extension.
@apps.tool(resource_uri=CARD_URI)
async def get_pokemon_info(name_or_id: str) -> CallToolResult:
    """Get detailed information about a Pokemon by name or ID.

    Args:
        name_or_id: Pokemon name or ID to lookup
    """
    logger.info("[TOOL] get_pokemon_info", identifier=name_or_id)

    try:
        return _call_tool_result(await POKEMON_TOOLS["get_pokemon_info"](name_or_id))
    except Exception as e:
        return _tool_error("get_pokemon_info", e)


@apps.tool(resource_uri=STATS_URI)
async def analyze_pokemon_stats(name_or_id: str) -> CallToolResult:
    """Analyze Pokemon stats and provide insights.

    Args:
        name_or_id: Pokemon name or ID to analyze
    """
    logger.info("[TOOL] analyze_pokemon_stats", identifier=name_or_id)

    try:
        return _call_tool_result(
            await POKEMON_TOOLS["analyze_pokemon_stats"](name_or_id)
        )
    except Exception as e:
        return _tool_error("analyze_pokemon_stats", e)


@apps.tool(resource_uri=CARD_URI)
async def get_pokedex_entry(pokemon: str) -> CallToolResult:
    """Get a complete Pokédex entry for a Pokémon, including flavor texts.

    Returns a JSON object with types, base stats, abilities (with Spanish name
    and in-game description when PokéAPI has them), height, weight, flavor text
    descriptions (Spanish preferred, English fallback), generation, habitat,
    legendary/mythical status, capture rate, and defense: weak_to with 2x/4x
    multipliers, resists and immune_to. Ideal for narration by the Dexter persona.

    Args:
        pokemon: Pokémon name (e.g. 'pikachu') or Pokédex number (e.g. '25').
                 Alternate forms are supported (e.g. 'pikachu-alola').
    """
    logger.info("[TOOL] get_pokedex_entry", identifier=pokemon)

    try:
        return _call_tool_result(await POKEMON_TOOLS["get_pokedex_entry"](pokemon))
    except Exception as e:
        return _tool_error("get_pokedex_entry", e)


@apps.tool(
    resource_uri=EVOLUTION_URI,
    description=(
        "Get the evolution line (línea evolutiva) of a Pokémon as a tree: what a "
        "Pokémon evolves into (¿en qué evoluciona?), who it evolves from "
        "(¿de quién evoluciona?), and how (level, item, friendship, trade, time "
        "of day, location...). Use it for ANY question about evolution, "
        "evolutions, pre-evolutions, baby Pokémon or branching evolutions (e.g. "
        "Eevee), instead of answering from memory.\n\n"
        "Returns a JSON tree: each node has name, id, types, total_bst, sprite, "
        "is_baby, via (every way of evolving into it) and evolves_to; the "
        "queried species has queried=true. A Pokémon that does not evolve "
        "returns a single node. `evolutions` lists every step as "
        "'from -> to (conditions)'."
    ),
)
async def get_evolution_chain(pokemon: str) -> CallToolResult:
    """Get the evolution line of a Pokémon (description set above).

    Args:
        pokemon: Pokémon name (e.g. 'eevee') or Pokédex number (e.g. '133').
                 Any member of the line works.
    """
    logger.info("[TOOL] get_evolution_chain", identifier=pokemon)

    try:
        return _call_tool_result(await POKEMON_TOOLS["get_evolution_chain"](pokemon))
    except Exception as e:
        return _tool_error("get_evolution_chain", e)


# `pokemon_names` advertises its size bounds in `tools/list`. They go in
# `json_schema_extra` rather than `min_length`/`max_length` so out-of-range lists
# still reach the tool, which answers with an actionable error instead of
# pydantic's generic validation message.
CompareNames = Annotated[
    list[str],
    Field(
        description=f"List of {COMPARE_MIN_POKEMON}–{COMPARE_MAX_POKEMON} Pokémon "
        "names or Pokédex IDs.",
        json_schema_extra={
            "minItems": COMPARE_MIN_POKEMON,
            "maxItems": COMPARE_MAX_POKEMON,
        },
    ),
]
TeamNames = Annotated[
    list[str],
    Field(
        description=f"List of {TEAM_MIN_SIZE}–{TEAM_MAX_SIZE} Pokémon names or "
        "Pokédex IDs.",
        json_schema_extra={"minItems": TEAM_MIN_SIZE, "maxItems": TEAM_MAX_SIZE},
    ),
]


@apps.tool(
    resource_uri=STATS_URI,
    description=(
        f"Compare base stats of {COMPARE_MIN_POKEMON}–{COMPARE_MAX_POKEMON} "
        f"Pokémon side by side. For more than {COMPARE_MAX_POKEMON}, call this "
        "tool multiple times in batches.\n\n"
        "Returns a markdown table with HP, Attack, Defense, Sp. Atk, Sp. Def, "
        "Speed and total for each Pokémon, plus which one leads each stat."
    ),
)
async def compare_pokemon(pokemon_names: CompareNames) -> CallToolResult:
    """Compare the base stats of several Pokémon (description set above)."""
    logger.info("[TOOL] compare_pokemon", pokemon=pokemon_names)

    try:
        return _call_tool_result(await POKEMON_TOOLS["compare_pokemon"](pokemon_names))
    except Exception as e:
        return _tool_error("compare_pokemon", e)


@apps.tool(resource_uri=SEARCH_URI)
async def search_pokemon(limit: int = 20, offset: int = 0) -> CallToolResult:
    """Search for Pokemon with pagination.

    Args:
        limit: Maximum number of results (default: 20)
        offset: Offset for pagination (default: 0)
    """
    logger.info("[TOOL] search_pokemon", limit=limit, offset=offset)

    try:
        return _call_tool_result(
            await POKEMON_TOOLS["search_pokemon"](limit=limit, offset=offset)
        )
    except Exception as e:
        return _tool_error("search_pokemon", e)


@apps.tool(resource_uri=TYPES_URI)
async def get_type_effectiveness(attacking_type: str) -> CallToolResult:
    """Get type effectiveness chart for a Pokemon type.

    Args:
        attacking_type: The attacking type name (e.g., 'fire', 'water', 'electric')
    """
    logger.info("[TOOL] get_type_effectiveness", attacking_type=attacking_type)

    try:
        return _call_tool_result(
            await POKEMON_TOOLS["get_type_effectiveness"](attacking_type)
        )
    except Exception as e:
        return _tool_error("get_type_effectiveness", e)


@apps.tool(
    resource_uri=TEAM_URI,
    description=(
        f"Analyze a team of {TEAM_MIN_SIZE}–{TEAM_MAX_SIZE} Pokémon fetched in "
        f"parallel (a team holds at most {TEAM_MAX_SIZE}). To compare more "
        "Pokémon by stats, use compare_pokemon.\n\n"
        "Returns a JSON object with per-member data (types, base stats, BST, "
        "battle roles, and defense: weak_to with 2x/4x multipliers, resists, "
        "immune_to) plus team-wide metrics: average BST, type coverage, "
        "fastest/strongest/bulkiest members, role distribution, and "
        "shared_weaknesses (attacking types that hit 2+ members super-effectively)."
    ),
)
async def analyze_team(pokemon_names: TeamNames) -> CallToolResult:
    """Analyze a team of Pokémon (description set above)."""
    logger.info("[TOOL] analyze_team", team=pokemon_names)

    try:
        return _call_tool_result(await POKEMON_TOOLS["analyze_team"](pokemon_names))
    except Exception as e:
        return _tool_error("analyze_team", e)


# Create MCP server instance (host/port are transport options in SDK v2, see run_server)
app = MCPServer(
    "Pokemon MCP Server",
    version=__version__,
    lifespan=lifespan,
    extensions=[apps],
)


# Resource handlers - Dynamic Pokemon Resources
@app.resource("pokemon://info/{name_or_id}")
async def pokemon_info_resource(name_or_id: str) -> str:
    """Get detailed Pokemon information as a resource.

    Args:
        name_or_id: Pokemon name or ID to lookup
    """
    logger.info("[RESOURCE] pokemon://info", identifier=name_or_id)

    try:
        content = await resource_manager.get_resource(f"pokemon://info/{name_or_id}")
        return content.text
    except Exception as e:
        error_msg = f"❌ Error: {str(e)}"
        logger.error("[RESOURCE] pokemon://info error", error=str(e))
        return error_msg


@app.resource("pokemon://stats/{name_or_id}")
async def pokemon_stats_resource(name_or_id: str) -> str:
    """Get Pokemon statistics analysis as a resource.

    Args:
        name_or_id: Pokemon name or ID to analyze
    """
    logger.info("[RESOURCE] pokemon://stats", identifier=name_or_id)

    try:
        content = await resource_manager.get_resource(f"pokemon://stats/{name_or_id}")
        return content.text
    except Exception as e:
        error_msg = f"❌ Error: {str(e)}"
        logger.error("[RESOURCE] pokemon://stats error", error=str(e))
        return error_msg


@app.resource("pokemon://type/{type_name}")
async def pokemon_type_resource(type_name: str) -> str:
    """Get type effectiveness information as a resource.

    Args:
        type_name: Pokemon type name (e.g., 'fire', 'water', 'electric')
    """
    logger.info("[RESOURCE] pokemon://type", type_name=type_name)

    try:
        content = await resource_manager.get_resource(f"pokemon://type/{type_name}")
        return content.text
    except Exception as e:
        error_msg = f"❌ Error: {str(e)}"
        logger.error("[RESOURCE] pokemon://type error", error=str(e))
        return error_msg


@app.resource("pokemon://comparison/{pokemon1}/{pokemon2}")
async def pokemon_comparison_resource(pokemon1: str, pokemon2: str) -> str:
    """Get Pokemon comparison as a resource.

    Args:
        pokemon1: First Pokemon name
        pokemon2: Second Pokemon name
    """
    logger.info("[RESOURCE] pokemon://comparison", pokemon1=pokemon1, pokemon2=pokemon2)

    try:
        content = await resource_manager.get_resource(
            f"pokemon://comparison/{pokemon1}/{pokemon2}"
        )
        return content.text
    except Exception as e:
        error_msg = f"❌ Error: {str(e)}"
        logger.error("[RESOURCE] pokemon://comparison error", error=str(e))
        return error_msg


# Prompt handlers - Educational Prompts
@app.prompt("educational/pokemon-analysis")
async def pokemon_analysis_prompt(
    pokemon_name: str, analysis_type: str = "general", user_level: str = "beginner"
) -> list[Message]:
    """Educational prompt for Pokemon analysis.

    Args:
        pokemon_name: Name of the Pokemon to analyze
        analysis_type: Type of analysis (general, battle, competitive)
        user_level: User experience level (beginner, intermediate, advanced)
    """
    logger.info(
        "pokemon_analysis_prompt called",
        pokemon_name=pokemon_name,
        analysis_type=analysis_type,
        user_level=user_level,
    )

    try:
        result = await educational_prompts.create_pokemon_analysis_prompt(
            pokemon_name, analysis_type, user_level
        )
        return _prompt_messages(result)
    except Exception as e:
        logger.error("pokemon_analysis_prompt failed", error=str(e))
        return [UserMessage(f"❌ Error: {str(e)}")]


@app.prompt("educational/team-building")
async def team_building_prompt(
    theme: str = "balanced",
    format: str = "casual",
    restrictions: str | None = None,
) -> list[Message]:
    """Educational prompt for team building guidance.

    Args:
        theme: Team theme (balanced, offensive, defensive, type-specific)
        format: Battle format (casual, competitive, tournament)
        restrictions: Optional comma-separated restrictions
            (e.g. "no legendaries, gen 1 only")
    """
    restriction_list = _split_csv(restrictions)
    logger.info(
        "team_building_prompt called",
        theme=theme,
        format=format,
        restrictions=restriction_list,
    )

    try:
        result = await educational_prompts.create_team_building_prompt(
            theme, format, restriction_list or None
        )
        return _prompt_messages(result)
    except Exception as e:
        logger.error("team_building_prompt failed", error=str(e))
        return [UserMessage(f"❌ Error: {str(e)}")]


@app.prompt("educational/type-effectiveness")
async def type_effectiveness_prompt(
    scenario: str = "learning",
    attacking_type: str | None = None,
    defending_types: str | None = None,
) -> list[Message]:
    """Educational prompt for type effectiveness learning.

    Args:
        scenario: Learning scenario (learning, quiz, battle-analysis)
        attacking_type: Specific attacking type to focus on
        defending_types: Comma-separated defending types to analyze
            (e.g. "water,grass")
    """
    defending_list = _split_csv(defending_types)
    logger.info(
        "type_effectiveness_prompt called",
        scenario=scenario,
        attacking_type=attacking_type,
        defending_types=defending_list,
    )

    try:
        result = await educational_prompts.create_type_effectiveness_prompt(
            scenario, attacking_type, defending_list or None
        )
        return _prompt_messages(result)
    except Exception as e:
        logger.error("type_effectiveness_prompt failed", error=str(e))
        return [UserMessage(f"❌ Error: {str(e)}")]


# Battle Prompts
@app.prompt("battle/strategy")
async def battle_strategy_prompt(
    user_team: str,
    opponent_team: str | None = None,
    battle_format: str = "singles",
    strategy_focus: str = "balanced",
) -> list[Message]:
    """Battle strategy planning prompt.

    Args:
        user_team: Comma-separated Pokemon names in the user's team
            (e.g. "pikachu,charizard"); up to 6, extras are ignored
        opponent_team: Optional comma-separated opponent Pokemon names;
            up to 6, extras are ignored
        battle_format: singles, doubles, or multi
        strategy_focus: offensive, defensive, balanced, or utility
    """
    user_list = _split_csv(user_team)[:PROMPT_TEAM_MAX]
    opponent_list = _split_csv(opponent_team)[:PROMPT_TEAM_MAX]
    logger.info(
        "battle_strategy_prompt called",
        user_team=user_list,
        opponent_team=opponent_list,
        battle_format=battle_format,
        strategy_focus=strategy_focus,
    )

    try:
        result = await battle_prompts.create_battle_strategy_prompt(
            user_list, opponent_list or None, battle_format, strategy_focus
        )
        return _prompt_messages(result)
    except Exception as e:
        logger.error("battle_strategy_prompt failed", error=str(e))
        return [UserMessage(f"❌ Error: {str(e)}")]


@app.prompt("battle/matchup-analysis")
async def matchup_analysis_prompt(
    pokemon1: str, pokemon2: str, scenario: str = "1v1", environment: str = "neutral"
) -> list[Message]:
    """Pokemon matchup analysis prompt.

    Args:
        pokemon1: First Pokemon name
        pokemon2: Second Pokemon name
        scenario: 1v1, team-context, or switch-prediction
        environment: neutral, weather, terrain effects
    """
    logger.info(
        "matchup_analysis_prompt called",
        pokemon1=pokemon1,
        pokemon2=pokemon2,
        scenario=scenario,
        environment=environment,
    )

    try:
        result = await battle_prompts.create_matchup_analysis_prompt(
            pokemon1, pokemon2, scenario, environment
        )
        return _prompt_messages(result)
    except Exception as e:
        logger.error("matchup_analysis_prompt failed", error=str(e))
        return [UserMessage(f"❌ Error: {str(e)}")]


@app.prompt("battle/team-preview")
async def team_preview_prompt(
    team: str,
    analysis_depth: str = "standard",
    focus_areas: str | None = None,
) -> list[Message]:
    """Team preview analysis prompt.

    Args:
        team: Comma-separated Pokemon names to analyze
            (e.g. "gengar,mewtwo,dragonite"); up to 6, extras are ignored
        analysis_depth: quick, standard, or comprehensive
        focus_areas: Optional comma-separated areas to focus on
            (e.g. "offense,synergy")
    """
    team_list = _split_csv(team)[:PROMPT_TEAM_MAX]
    focus_list = _split_csv(focus_areas)
    logger.info(
        "team_preview_prompt called",
        team=team_list,
        analysis_depth=analysis_depth,
        focus_areas=focus_list,
    )

    try:
        result = await battle_prompts.create_team_preview_prompt(
            team_list, analysis_depth, focus_list or None
        )
        return _prompt_messages(result)
    except Exception as e:
        logger.error("team_preview_prompt failed", error=str(e))
        return [UserMessage(f"❌ Error: {str(e)}")]


async def create_server() -> MCPServer:
    """Create and configure the MCP server."""
    logger.info(
        "Creating MCP server", server_name="Pokemon MCP Server", version="0.1.0"
    )

    return app


def run_server() -> None:
    """Run the MCP server."""
    logger.info("[SERVER] Starting", transport=settings.transport)

    try:
        if settings.transport == "stdio":
            logging.getLogger("uvicorn").setLevel(logging.WARNING)
            logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
            app.run(transport="stdio")
        else:
            import uvicorn

            # Passing the real bind host keeps DNS rebinding protection off, as in v1;
            # with the default (127.0.0.1) public Host headers would get 421.
            uvicorn.run(
                app.streamable_http_app(host=settings.server_host),
                host=settings.server_host,
                port=settings.server_port,
                workers=settings.uvicorn_workers,
                timeout_keep_alive=settings.uvicorn_timeout_keep_alive,
                access_log=settings.uvicorn_access_log,
            )
    except KeyboardInterrupt:
        logger.info("Server shutdown requested")
    except Exception as e:
        logger.error("Server error", error=str(e), exc_info=True)
        raise


if __name__ == "__main__":
    run_server()
