"""/crafty start restarts a running server after confirmation."""

from __future__ import annotations

import pytest

from main_bot.cogs.production.crafty_controller import (
    CraftyController,
    StartRestartPromptView,
    build_player_restart_embed,
    build_restart_prompt_embed,
    crafty_player_count,
    crafty_server_is_running,
    crafty_server_name,
)


def test_crafty_server_helpers_read_stats() -> None:
    stats = {
        "running": True,
        "online": 2,
        "server_id": {"server_name": "FTB Evolution 2"},
    }
    assert crafty_server_is_running(stats) is True
    assert crafty_player_count(stats) == 2
    assert crafty_server_name(stats, "abc") == "FTB Evolution 2"
    assert crafty_server_is_running({"running": False}) is False
    assert crafty_player_count({"online": "nope"}) == 0
    assert crafty_server_name({}, "abc") == "Server abc"


def test_restart_prompt_embed_asks_to_restart() -> None:
    embed = build_restart_prompt_embed("FTB Evolution 2")
    assert embed.title == "Server is up"
    assert "Server is up. Are you trying to restart the server?" in (embed.description or "")
    assert "FTB Evolution 2" in (embed.description or "")


def test_player_restart_embed_mentions_online_players() -> None:
    embed = build_player_restart_embed("Vanilla", 1)
    assert "1" in (embed.description or "")
    assert "player" in (embed.description or "")
    assert "Vanilla" in (embed.description or "")


@pytest.mark.asyncio
async def test_start_restart_prompt_view_has_yes_and_cancel() -> None:
    view = StartRestartPromptView(None, "server-1", "Vanilla", 0)
    labels = [getattr(item, "label", None) for item in view.children]
    assert labels == ["Yes, restart", "Cancel"]
    assert view.timeout == 60.0


def test_crafty_parent_has_start_without_restart_subcommand() -> None:
    children = CraftyController.crafty_parent.children
    assert "start" in children
    assert "restart" not in children
    assert children["start"].description == (
        "Start a Minecraft server, or restart it if it is already running"
    )
