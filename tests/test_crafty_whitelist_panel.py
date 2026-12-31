"""Whitelist panel paging, embed text, and add/remove controls."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import nextcord
import pytest

from main_bot.cogs.production.crafty_controller import (
    WHITELIST_SELECT_PAGE_SIZE,
    WhitelistPanelView,
    _normalize_minecraft_java_username,
    build_whitelist_panel_embed,
    clamp_whitelist_page,
    whitelist_page_count,
    whitelist_page_slice,
)


def test_normalize_minecraft_java_username():
    assert _normalize_minecraft_java_username("  Steve_1  ") == "Steve_1"
    assert _normalize_minecraft_java_username("ab") is None
    assert _normalize_minecraft_java_username("bad-name") is None
    assert _normalize_minecraft_java_username("") is None


def test_whitelist_paging_for_select_limit():
    names = [f"Player{i:02d}" for i in range(26)]
    assert whitelist_page_count(0) == 1
    assert whitelist_page_count(25) == 1
    assert whitelist_page_count(26) == 2
    assert clamp_whitelist_page(-1, 26) == 0
    assert clamp_whitelist_page(9, 26) == 1
    assert whitelist_page_slice(names, 0) == names[:WHITELIST_SELECT_PAGE_SIZE]
    assert whitelist_page_slice(names, 1) == names[WHITELIST_SELECT_PAGE_SIZE:]


def test_whitelist_panel_embed_lists_names_and_selection():
    empty = build_whitelist_panel_embed([])
    assert empty.description == "_No usernames stored yet._"

    embed = build_whitelist_panel_embed(
        ["Alex", "Steve"],
        selected="Steve",
        notice="✅ Added `Steve` to the shared whitelist list.",
    )
    assert "• `Alex`" in embed.description
    assert "• `Steve`" in embed.description
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Selected"] == "`Steve`"
    assert "Added `Steve`" in fields["Last action"]


def _button_labels(view: WhitelistPanelView) -> list[str]:
    return [child.label for child in view.children if isinstance(child, nextcord.ui.Button)]


def _selects(view: WhitelistPanelView) -> list[nextcord.ui.Select]:
    return [child for child in view.children if isinstance(child, nextcord.ui.Select)]


@pytest.mark.asyncio
async def test_empty_panel_has_add_and_apply_without_dropdown():
    view = WhitelistPanelView(cog=MagicMock(), owner_id=1, names=[])
    assert _selects(view) == []
    assert _button_labels(view) == ["Add", "Remove", "Apply to online servers"]
    remove = next(child for child in view.children if getattr(child, "label", None) == "Remove")
    assert remove.disabled is True


@pytest.mark.asyncio
async def test_long_list_pages_the_dropdown():
    names = [f"Player{i:02d}" for i in range(26)]
    view = WhitelistPanelView(cog=MagicMock(), owner_id=1, names=names, page=1)
    selects = _selects(view)
    assert len(selects) == 1
    assert [option.value for option in selects[0].options] == ["Player25"]
    assert _button_labels(view) == [
        "Add",
        "Remove",
        "Apply to online servers",
        "Previous",
        "Next",
    ]
    previous = next(child for child in view.children if getattr(child, "label", None) == "Previous")
    nxt = next(child for child in view.children if getattr(child, "label", None) == "Next")
    assert previous.disabled is False
    assert nxt.disabled is True


@pytest.mark.asyncio
async def test_handle_add_reloads_panel_from_database():
    cog = MagicMock()
    cog.automation_db.add_whitelist_username = AsyncMock(return_value=True)
    cog.automation_db.list_whitelist_usernames = AsyncMock(return_value=["Alex", "Steve"])

    view = WhitelistPanelView(cog=cog, owner_id=42, names=["Alex"])
    interaction = MagicMock()
    interaction.user.id = 42
    interaction.response.is_done.return_value = False
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()

    await view.handle_add(interaction, "Steve")

    cog.automation_db.add_whitelist_username.assert_awaited_once_with("Steve")
    interaction.response.edit_message.assert_awaited_once()
    kwargs = interaction.response.edit_message.await_args.kwargs
    assert kwargs["view"] is view
    assert "• `Steve`" in kwargs["embed"].description
    assert view.selected == "Steve"


@pytest.mark.asyncio
async def test_handle_add_rejects_invalid_username():
    cog = MagicMock()
    cog.automation_db = MagicMock()
    view = WhitelistPanelView(cog=cog, owner_id=42, names=[])
    interaction = MagicMock()
    interaction.user.id = 42
    interaction.response.send_message = AsyncMock()

    await view.handle_add(interaction, "no")

    cog.automation_db.add_whitelist_username.assert_not_called()
    interaction.response.send_message.assert_awaited_once()
    assert "Invalid username" in interaction.response.send_message.await_args.args[0]
