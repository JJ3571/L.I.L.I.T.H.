"""Join address shown by /crafty status."""

from __future__ import annotations

from main_bot.cogs.production.crafty_controller import format_crafty_server_address


def test_format_crafty_server_address_uses_server_ip() -> None:
    stats = {
        "server_id": {
            "server_ip": "modded.lif3gaming.gg",
            "server_port": 25566,
        }
    }
    assert format_crafty_server_address(stats) == "modded.lif3gaming.gg"


def test_format_crafty_server_address_strips_whitespace() -> None:
    stats = {"server_id": {"server_ip": "  vanilla.lif3gaming.gg  "}}
    assert format_crafty_server_address(stats) == "vanilla.lif3gaming.gg"


def test_format_crafty_server_address_unknown_when_missing() -> None:
    assert format_crafty_server_address({}) == "Unknown"
    assert format_crafty_server_address({"server_id": {}}) == "Unknown"
    assert format_crafty_server_address({"server_id": {"server_ip": "   "}}) == "Unknown"
    assert format_crafty_server_address(None) == "Unknown"
