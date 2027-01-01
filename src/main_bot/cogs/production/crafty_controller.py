import nextcord
from nextcord.ext import commands, tasks
from nextcord import slash_command, SlashOption
import asyncio
import logging
import re
from typing import Any, List, Optional, Tuple
from datetime import datetime, timedelta
import json

from main_bot.cog_log_mixin import CogLogMixin
from main_bot.guild_settings import is_bot_admin
from main_bot.server_configs.config import CRAFTY_BASE_URL, CRAFTY_API_KEY, GUILD_ID, IS_DEVELOPMENT
from main_bot.utils.crafty_api import CraftyAPI, format_player_count, format_server_version
from main_bot.utils.crafty_automation import CraftyAutomationDB, ServerAutomationConfig
from main_bot.utils.admin_command_manager import admin_command_manager

logger = logging.getLogger(__name__)

# Java edition: 3–16 chars, [a-zA-Z0-9_]
MINECRAFT_JAVA_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,16}$")


def _normalize_minecraft_java_username(raw: str) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip()
    if not MINECRAFT_JAVA_USERNAME_RE.match(s):
        return None
    return s


def format_crafty_server_address(stats: Any) -> str:
    """Return the player join hostname from Crafty stats.

    Crafty stores the public hostname in ``server_ip``. SRV records map each
    hostname to its game port, so the displayed address omits the port.
    """
    server_info = stats.get("server_id") if isinstance(stats, dict) else None
    raw = ""
    if isinstance(server_info, dict):
        raw = server_info.get("server_ip") or ""
    address = str(raw).strip()
    return address or "Unknown"


def crafty_server_name(stats: Any, server_id: str) -> str:
    """Return the Crafty display name for a server."""
    server_info = stats.get("server_id") if isinstance(stats, dict) else None
    if isinstance(server_info, dict):
        name = str(server_info.get("server_name") or "").strip()
        if name:
            return name
    return f"Server {server_id}"


def crafty_player_count(stats: Any) -> int:
    """Return the online player count from Crafty stats."""
    if not isinstance(stats, dict):
        return 0
    try:
        return max(0, int(stats.get("online") or 0))
    except (TypeError, ValueError):
        return 0


def crafty_server_is_running(stats: Any) -> bool:
    """True when Crafty reports the server process as running."""
    return bool(isinstance(stats, dict) and stats.get("running"))


# Discord select menus hold at most 25 options. Ephemeral interaction tokens last ~15 minutes.
WHITELIST_SELECT_PAGE_SIZE = 25
WHITELIST_PANEL_TIMEOUT = 900.0


def whitelist_page_count(name_count: int) -> int:
    if name_count <= 0:
        return 1
    return (name_count + WHITELIST_SELECT_PAGE_SIZE - 1) // WHITELIST_SELECT_PAGE_SIZE


def clamp_whitelist_page(page: int, name_count: int) -> int:
    return max(0, min(page, whitelist_page_count(name_count) - 1))


def whitelist_page_slice(names: List[str], page: int) -> List[str]:
    page = clamp_whitelist_page(page, len(names))
    start = page * WHITELIST_SELECT_PAGE_SIZE
    return names[start : start + WHITELIST_SELECT_PAGE_SIZE]


def build_whitelist_panel_embed(
    names: List[str],
    *,
    page: int = 0,
    selected: Optional[str] = None,
    notice: Optional[str] = None,
) -> nextcord.Embed:
    """Embed for the ephemeral /crafty whitelist panel."""
    page = clamp_whitelist_page(page, len(names))
    embed = nextcord.Embed(
        title="📋 Shared whitelist",
        color=0x0099FF,
    )
    if names:
        body = "\n".join(f"• `{n}`" for n in names)
        if len(body) > 3900:
            body = body[:3897] + "…"
        embed.description = body
    else:
        embed.description = "_No usernames stored yet._"
    if notice:
        embed.add_field(name="Last action", value=notice, inline=False)
    if selected and selected in names:
        embed.add_field(name="Selected", value=f"`{selected}`", inline=True)
    pages = whitelist_page_count(len(names))
    footer = "Add a name, select one to remove, then apply to online servers."
    if pages > 1:
        footer = f"Page {page + 1}/{pages} • {footer}"
    embed.set_footer(text=footer)
    return embed


def conditional_slash_command(*args, **kwargs):
    """Decorator that conditionally registers slash commands based on admin settings"""
    def decorator(func):
        command_name = func.__name__
        if admin_command_manager.is_command_enabled("CraftyController", command_name):
            return slash_command(*args, **kwargs)(func)
        else:
            # Create a dummy command object to handle autocomplete decorators
            class DummyCommand:
                def __init__(self, func):
                    self.func = func
                    self._disabled_admin_command = True
                
                def on_autocomplete(self, param_name):
                    """Dummy autocomplete decorator for disabled commands"""
                    def autocomplete_decorator(autocomplete_func):
                        # Just return the function unchanged
                        return autocomplete_func
                    return autocomplete_decorator
                
                def __call__(self, *args, **kwargs):
                    return self.func(*args, **kwargs)
            
            return DummyCommand(func)
    return decorator

def admin_only_check():
    """Check if user is a bot admin (Discord Administrator or configured admin roles)."""
    def predicate(interaction: nextcord.Interaction):
        return isinstance(interaction.user, nextcord.Member) and is_bot_admin(interaction.user)
    return predicate

def build_restart_prompt_embed(server_name: str) -> nextcord.Embed:
    """Ephemeral prompt shown when /crafty start is used on a running server."""
    return nextcord.Embed(
        title="Server is up",
        description=(
            f"**{server_name}**\n\n"
            "Server is up. Are you trying to restart the server?"
        ),
        color=0xFF9900,
    )


def build_player_restart_embed(
    server_name: str,
    player_count: int,
    *,
    created_at=None,
) -> nextcord.Embed:
    """Confirm a restart that would disconnect online players."""
    embed = nextcord.Embed(
        title="⚠️ Server Has Active Players",
        description=(
            f"**{server_name}** currently has **{player_count}** "
            f"player{'s' if player_count != 1 else ''} online.\n\n"
            "Restarting now would disconnect them. Do you want to continue?"
        ),
        color=0xFF9900,
        timestamp=created_at,
    )
    embed.add_field(
        name="⏱️ Timeout",
        value="This confirmation will expire in 60 seconds.",
        inline=False,
    )
    return embed


class RestartConfirmationView(nextcord.ui.View):
    """Confirmation view for restarting servers with active players"""
    
    def __init__(self, crafty_api, server_id: str, server_name: str, player_count: int):
        super().__init__(timeout=60.0)
        self.crafty_api = crafty_api
        self.server_id = server_id
        self.server_name = server_name
        self.player_count = player_count
        self.result = None
    
    @nextcord.ui.button(label="✅ Yes, Restart Server", style=nextcord.ButtonStyle.danger)
    async def confirm_restart(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        await interaction.response.defer()
        
        success = await self.crafty_api.restart_server(self.server_id)
        if success:
            embed = nextcord.Embed(
                title="🔄 Server Restarting",
                description=f"**{self.server_name}** is now restarting...\n\n"
                           f"⚠️ **{self.player_count}** player{'s' if self.player_count != 1 else ''} will be disconnected.\n"
                           f"This may take a few minutes.",
                color=0x0099ff,
                timestamp=interaction.created_at
            )
        else:
            embed = nextcord.Embed(
                title="❌ Restart Failed",
                description="Failed to restart server. Check Crafty Controller logs.",
                color=0xff0000,
                timestamp=interaction.created_at
            )
        
        # Disable all buttons and update the message  
        for item in self.children:
            item.disabled = True
        
        await interaction.edit_original_message(embed=embed, view=self)
        self.stop()
    
    @nextcord.ui.button(label="❌ Cancel", style=nextcord.ButtonStyle.secondary)
    async def cancel_restart(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        embed = nextcord.Embed(
            title="✅ Restart Cancelled",
            description=f"Server restart cancelled. **{self.server_name}** will continue running.",
            color=0x00ff00,
            timestamp=interaction.created_at
        )
        
        # Disable all buttons and update the message
        for item in self.children:
            item.disabled = True
            
        await interaction.response.edit_message(embed=embed, view=self)
        self.stop()
    
    async def on_timeout(self):
        # Disable all buttons when the view times out
        for item in self.children:
            item.disabled = True


class StartRestartPromptView(nextcord.ui.View):
    """Ask whether /crafty start should restart a server that is already running."""

    def __init__(
        self,
        crafty_api,
        server_id: str,
        server_name: str,
        player_count: int,
    ):
        super().__init__(timeout=60.0)
        self.crafty_api = crafty_api
        self.server_id = server_id
        self.server_name = server_name
        self.player_count = player_count

    @nextcord.ui.button(label="Yes, restart", style=nextcord.ButtonStyle.danger)
    async def confirm_restart(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        await interaction.response.defer()
        stats = await self.crafty_api.get_server_stats(self.server_id)
        player_count = crafty_player_count(stats) if stats else self.player_count
        server_name = crafty_server_name(stats, self.server_id) if stats else self.server_name

        if stats and not crafty_server_is_running(stats):
            embed = nextcord.Embed(
                title="Server is offline",
                description=f"**{server_name}** is no longer running. Use `/crafty start` to start it.",
                color=0xFF9900,
                timestamp=interaction.created_at,
            )
            for item in self.children:
                item.disabled = True
            await interaction.edit_original_message(embed=embed, view=self)
            self.stop()
            return

        if player_count > 0:
            view = RestartConfirmationView(
                self.crafty_api, self.server_id, server_name, player_count
            )
            await interaction.edit_original_message(
                embed=build_player_restart_embed(
                    server_name, player_count, created_at=interaction.created_at
                ),
                view=view,
            )
            self.stop()
            return

        success = await self.crafty_api.restart_server(self.server_id)
        if success:
            embed = nextcord.Embed(
                title="🔄 Server Restarting",
                description=f"**{server_name}** is now restarting...\n\nThis may take a few minutes.",
                color=0x0099FF,
                timestamp=interaction.created_at,
            )
        else:
            embed = nextcord.Embed(
                title="❌ Restart Failed",
                description="Failed to restart server. Check Crafty Controller logs.",
                color=0xFF0000,
                timestamp=interaction.created_at,
            )
        for item in self.children:
            item.disabled = True
        await interaction.edit_original_message(embed=embed, view=self)
        self.stop()

    @nextcord.ui.button(label="Cancel", style=nextcord.ButtonStyle.secondary)
    async def cancel_restart(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        embed = nextcord.Embed(
            title="Restart cancelled",
            description=f"**{self.server_name}** will continue running.",
            color=0x00FF00,
            timestamp=interaction.created_at,
        )
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embed=embed, view=self)
        self.stop()

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class AddWhitelistUsernameModal(nextcord.ui.Modal):
    """Collect a Java username for the shared whitelist panel."""

    def __init__(self, panel: "WhitelistPanelView"):
        super().__init__("Add whitelist username", timeout=5 * 60)
        self.panel = panel
        self.username = nextcord.ui.TextInput(
            label="Java username",
            placeholder="Steve",
            min_length=3,
            max_length=16,
            required=True,
        )
        self.add_item(self.username)

    async def callback(self, interaction: nextcord.Interaction) -> None:
        await self.panel.handle_add(interaction, self.username.value)


class WhitelistPanelView(nextcord.ui.View):
    """Ephemeral controls for the shared Crafty whitelist list."""

    def __init__(
        self,
        cog: Any,
        owner_id: int,
        names: List[str],
        *,
        page: int = 0,
        selected: Optional[str] = None,
        notice: Optional[str] = None,
    ):
        super().__init__(timeout=WHITELIST_PANEL_TIMEOUT)
        self.cog = cog
        self.owner_id = owner_id
        self.names = list(names)
        self.page = clamp_whitelist_page(page, len(self.names))
        self.selected = selected if selected in self.names else None
        self.notice = notice
        self._rebuild_items()

    def panel_embed(self) -> nextcord.Embed:
        return build_whitelist_panel_embed(
            self.names,
            page=self.page,
            selected=self.selected,
            notice=self.notice,
        )

    def _rebuild_items(self) -> None:
        self.clear_items()
        page_names = whitelist_page_slice(self.names, self.page)
        if page_names:
            select = nextcord.ui.Select(
                placeholder="Select a username to remove",
                min_values=1,
                max_values=1,
                options=[
                    nextcord.SelectOption(
                        label=name,
                        value=name,
                        default=(name == self.selected),
                    )
                    for name in page_names
                ],
                row=0,
            )
            select.callback = self._on_select
            self.add_item(select)

        add_btn = nextcord.ui.Button(label="Add", style=nextcord.ButtonStyle.success, row=1)
        add_btn.callback = self._on_add
        self.add_item(add_btn)

        remove_btn = nextcord.ui.Button(
            label="Remove",
            style=nextcord.ButtonStyle.danger,
            row=1,
            disabled=not self.selected,
        )
        remove_btn.callback = self._on_remove
        self.add_item(remove_btn)

        apply_btn = nextcord.ui.Button(
            label="Apply to online servers",
            style=nextcord.ButtonStyle.primary,
            row=1,
        )
        apply_btn.callback = self._on_apply
        self.add_item(apply_btn)

        pages = whitelist_page_count(len(self.names))
        if pages > 1:
            prev_btn = nextcord.ui.Button(
                label="Previous",
                style=nextcord.ButtonStyle.secondary,
                row=2,
                disabled=self.page <= 0,
            )
            prev_btn.callback = self._on_prev
            self.add_item(prev_btn)

            next_btn = nextcord.ui.Button(
                label="Next",
                style=nextcord.ButtonStyle.secondary,
                row=2,
                disabled=self.page >= pages - 1,
            )
            next_btn.callback = self._on_next
            self.add_item(next_btn)

    async def interaction_check(self, interaction: nextcord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This whitelist panel belongs to someone else.",
                ephemeral=True,
            )
            return False
        return True

    async def _reload_names(self) -> bool:
        if not self.cog.automation_db:
            return False
        self.names = await self.cog.automation_db.list_whitelist_usernames()
        self.page = clamp_whitelist_page(self.page, len(self.names))
        if self.selected not in self.names:
            self.selected = None
        self._rebuild_items()
        return True

    async def _refresh_panel(self, interaction: nextcord.Interaction) -> None:
        embed = self.panel_embed()
        if interaction.response.is_done():
            await interaction.edit_original_message(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def handle_add(self, interaction: nextcord.Interaction, raw_username: str) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This whitelist panel belongs to someone else.",
                ephemeral=True,
            )
            return
        if not self.cog.automation_db:
            await interaction.response.send_message("❌ Crafty database not available.", ephemeral=True)
            return
        name = _normalize_minecraft_java_username(raw_username)
        if not name:
            await interaction.response.send_message(
                "❌ Invalid username. Use 3–16 characters: letters, digits, and underscores only.",
                ephemeral=True,
            )
            return
        added = await self.cog.automation_db.add_whitelist_username(name)
        await self._reload_names()
        if name in self.names:
            self.selected = name
            self.page = self.names.index(name) // WHITELIST_SELECT_PAGE_SIZE
            self._rebuild_items()
        self.notice = (
            f"✅ Added `{name}` to the shared whitelist list."
            if added
            else f"`{name}` is already on the list."
        )
        await self._refresh_panel(interaction)

    async def _on_select(self, interaction: nextcord.Interaction) -> None:
        values = interaction.data.get("values") if interaction.data else None
        self.selected = values[0] if values else None
        self.notice = None
        self._rebuild_items()
        await self._refresh_panel(interaction)

    async def _on_add(self, interaction: nextcord.Interaction) -> None:
        await interaction.response.send_modal(AddWhitelistUsernameModal(self))

    async def _on_remove(self, interaction: nextcord.Interaction) -> None:
        if not self.cog.automation_db:
            await interaction.response.send_message("❌ Crafty database not available.", ephemeral=True)
            return
        if not self.selected:
            await interaction.response.send_message("Select a username first.", ephemeral=True)
            return
        name = self.selected
        removed = await self.cog.automation_db.remove_whitelist_username(name)
        await self._reload_names()
        self.notice = (
            f"✅ Removed `{name}` from the shared list."
            if removed
            else f"`{name}` was not on the list."
        )
        await self._refresh_panel(interaction)

    async def _on_apply(self, interaction: nextcord.Interaction) -> None:
        await interaction.response.defer()
        if not await self.cog._check_crafty_available(interaction):
            return
        if not self.cog.automation_db:
            await interaction.followup.send("❌ Crafty database not available.", ephemeral=True)
            return
        apply_embed = await self.cog.build_whitelist_apply_embed()
        await interaction.followup.send(embed=apply_embed, ephemeral=True)
        await self._reload_names()
        self.notice = "Applied the shared list to online servers."
        await self._refresh_panel(interaction)

    async def _on_prev(self, interaction: nextcord.Interaction) -> None:
        self.page = clamp_whitelist_page(self.page - 1, len(self.names))
        self.notice = None
        self._rebuild_items()
        await self._refresh_panel(interaction)

    async def _on_next(self, interaction: nextcord.Interaction) -> None:
        self.page = clamp_whitelist_page(self.page + 1, len(self.names))
        self.notice = None
        self._rebuild_items()
        await self._refresh_panel(interaction)

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True


class CraftyController(commands.Cog, CogLogMixin):
    """Discord cog for managing Minecraft servers via Crafty Controller"""
    
    def __init__(self, bot):
        self.bot = bot
        self.crafty_available = self._check_crafty_config()
        
        if self.crafty_available:
            self.crafty_api = CraftyAPI(CRAFTY_BASE_URL, CRAFTY_API_KEY)
            self.automation_db = CraftyAutomationDB(bot.pg_pool)
            self.cog_print(f"[CRAFTY] Initialized with URL: {CRAFTY_BASE_URL}")
            
            # Start automation tasks
            asyncio.create_task(self._init_automation())
        else:
            self.crafty_api = None
            self.automation_db = None
            self.cog_print("[CRAFTY] Not available - missing configuration")
            
        self._servers_cache = {}
        self._cache_time = None
        
        # Add conditional automation subcommands
        if self.crafty_available:
            self.add_automation_subcommands()
    
    def _check_crafty_config(self) -> bool:
        """Check if Crafty Controller configuration is available and valid"""
        try:
            # Check if all required config values are set and not placeholder values
            if not CRAFTY_BASE_URL or "your-crafty-domain.com" in CRAFTY_BASE_URL:
                return False
            if not CRAFTY_API_KEY or CRAFTY_API_KEY in ["your-api-key", "your-crafty-api-key"]:
                return False
            return True
        except:
            return False
    
    def cog_unload(self):
        """Clean up when cog is unloaded"""
        if hasattr(self, 'automation_monitor') and self.automation_monitor.is_running():
            self.automation_monitor.cancel()
        if self.crafty_api:
            asyncio.create_task(self.crafty_api.close())
    
    async def _init_automation(self):
        """Initialize the automation system"""
        try:
            await self.automation_db.init_database()
            self.automation_monitor.start()
            logger.info("Crafty automation system started")
        except Exception as e:
            logger.error(f"Failed to initialize automation system: {e}")
    
    @tasks.loop(minutes=5)  # Check every 5 minutes
    async def automation_monitor(self):
        """Monitor servers for auto-shutdown conditions"""
        if not self.crafty_available:
            return
        
        try:
            monitored_servers = await self.automation_db.get_all_monitored_servers()
            current_time = datetime.now()
            
            for config in monitored_servers:
                try:
                    # Get current server stats
                    stats = await self.crafty_api.get_server_stats(config.server_id)
                    if not stats:
                        continue
                    
                    server_name = stats.get("server_id", {}).get("server_name", f"Server {config.server_id}")
                    is_running = stats.get("running", False)
                    player_count = stats.get("online", 0)
                    
                    if not is_running:
                        continue  # Skip offline servers
                    
                    if player_count > 0:
                        # Players online - update last seen time
                        await self.automation_db.update_last_player_seen(
                            config.server_id, 
                            current_time.isoformat()
                        )
                        logger.debug(f"[AUTO] {server_name}: {player_count} players online, updating last seen")
                        continue
                    
                    # No players online - check if we should shutdown
                    if config.last_player_seen:
                        last_seen = datetime.fromisoformat(config.last_player_seen)
                        idle_time = current_time - last_seen
                        timeout_delta = timedelta(minutes=config.idle_timeout_minutes)
                        
                        if idle_time >= timeout_delta:
                            # Time to shutdown
                            logger.info(f"[AUTO] Shutting down idle server: {server_name} (idle for {idle_time})")
                            success = await self.crafty_api.stop_server(config.server_id)
                            
                            if success:
                                # Notify in a designated channel if configured
                                await self._notify_auto_shutdown(server_name, idle_time)
                            else:
                                logger.error(f"[AUTO] Failed to shutdown server: {server_name}")
                        else:
                            remaining = timeout_delta - idle_time
                            logger.debug(f"[AUTO] {server_name}: idle for {idle_time}, {remaining} until shutdown")
                    else:
                        # First time seeing 0 players, set the timestamp
                        await self.automation_db.update_last_player_seen(
                            config.server_id,
                            current_time.isoformat()
                        )
                        logger.info(f"[AUTO] {server_name}: Started idle timer (0 players)")
                        
                except Exception as e:
                    logger.error(f"Error processing server {config.server_id}: {e}")
                    
        except Exception as e:
            logger.error(f"Error in automation monitor: {e}")
    
    @automation_monitor.before_loop
    async def before_automation_monitor(self):
        """Wait for bot to be ready before starting automation"""
        await self.bot.wait_until_ready()
    
    async def _notify_auto_shutdown(self, server_name: str, idle_time: timedelta):
        """Notify about automatic server shutdown"""
        try:
            # You can customize this to send to a specific channel
            # For now, just log it
            logger.info(f"[AUTO-SHUTDOWN] {server_name} automatically stopped after {idle_time} of inactivity")
        except Exception as e:
            logger.error(f"Error sending shutdown notification: {e}")
    
    async def _refresh_servers_cache(self, force: bool = False) -> bool:
        """Refresh the servers cache if needed"""
        if not self.crafty_available or not self.crafty_api:
            return False
            
        import time
        current_time = time.time()
        
        # Cache for 60 seconds unless forced
        if not force and self._cache_time and (current_time - self._cache_time) < 60:
            return True
        
        try:
            servers = await self.crafty_api.get_servers()
            if servers is not None:
                # Use server_id as key (which can be string UUID or integer)
                self._servers_cache = {str(server["server_id"]): server for server in servers}
                self._cache_time = current_time
                logger.info(f"Cached {len(servers)} servers")
                return True
            return False
        except Exception as e:
            logger.error(f"Failed to refresh servers cache: {e}")
            return False
    
    async def _get_server_choices(self, current: str = "") -> list:
        """Get server choices for autocomplete"""
        await self._refresh_servers_cache()
        choices = []
        
        for server_id, server in self._servers_cache.items():
            name = server.get("server_name", f"Server {server_id}")
            # Only show server name in autocomplete, no ID
            if current.lower() in name.lower():
                choices.append(name)
        
        return choices[:25]  # Discord limit
    
    def _parse_server_choice(self, choice: str) -> Optional[str]:
        """Parse server ID from autocomplete choice"""
        try:
            logger.info(f"Parsing server choice: '{choice}'")
            
            # Look up server ID by name in the cache
            for server_id, server in self._servers_cache.items():
                server_name = server.get("server_name", f"Server {server_id}")
                if server_name == choice:
                    logger.info(f"Found server ID '{server_id}' for name '{choice}'")
                    return server_id
            
            # Fallback: try the old format for backwards compatibility
            if "(ID: " in choice and choice.endswith(")"):
                id_part = choice.split("(ID: ")[1][:-1]
                logger.info(f"Extracted server ID from old format: '{id_part}'")
                return id_part
            
            logger.warning(f"Could not find server ID for choice: '{choice}'")
                
        except Exception as e:
            logger.error(f"Error parsing server choice '{choice}': {e}")
            
        return None

    def _format_creation_date(self, created_str: str) -> str:
        """Format creation date for display"""
        try:
            from datetime import datetime
            # Parse the ISO format from the API
            created = datetime.fromisoformat(created_str.replace('Z', '+00:00'))
            return created.strftime("%b %d, %Y")
        except:
            return "Unknown"
    
    def _calculate_uptime(self, started_str: str) -> str:
        """Calculate uptime from started timestamp"""
        try:
            from datetime import datetime
            # Parse the started time (format: "2022-05-25 15:44:05")
            started = datetime.strptime(started_str, "%Y-%m-%d %H:%M:%S")
            now = datetime.now()
            uptime = now - started
            
            days = uptime.days
            hours, remainder = divmod(uptime.seconds, 3600)
            minutes, _ = divmod(remainder, 60)
            
            if days > 0:
                return f"{days}d {hours}h {minutes}m"
            elif hours > 0:
                return f"{hours}h {minutes}m"
            else:
                return f"{minutes}m"
        except:
            return "Unknown"
    
    async def _check_crafty_available(self, interaction: nextcord.Interaction) -> bool:
        """Check if Crafty Controller is available and respond with error if not"""
        if not self.crafty_available:
            embed = nextcord.Embed(
                title="❌ Crafty Controller Unavailable",
                description="Crafty Controller integration is not configured for this environment.",
                color=0xff0000
            )
            if IS_DEVELOPMENT:
                embed.add_field(
                    name="Development Note",
                    value="Crafty Controller is only available on the local development network.",
                    inline=False
                )
            else:
                embed.add_field(
                    name="Production Note", 
                    value="Crafty Controller needs to be configured for production deployment.",
                    inline=False
                )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return False
        return True

    @conditional_slash_command(
        name="crafty_automation",
        description="Configure server automation settings",
        guild_ids=[GUILD_ID]
    )
    async def automation_config(
        self,
        interaction: nextcord.Interaction,
        server: str = SlashOption(
            description="Select a server",
            autocomplete=True,
            required=True
        ),
        auto_shutdown: bool = SlashOption(
            description="Enable auto-shutdown when idle",
            required=False,
            default=None
        ),
        idle_timeout: int = SlashOption(
            description="Minutes of 0 players before shutdown (5-180, default: 10)",
            required=False,
            default=None,
            min_value=5,
            max_value=180
        ),
        always_online: bool = SlashOption(
            description="Keep server online 24/7 (overrides auto-shutdown)",
            required=False,
            default=None
        )
    ):
        """Configure automation settings for a server"""
        await interaction.response.defer()
        
        if not await self._check_crafty_available(interaction):
            return
        
        server_id = self._parse_server_choice(server)
        if not server_id:
            await interaction.followup.send("❌ Invalid server selection", ephemeral=True)
            return
        
        # Get current config
        config = await self.automation_db.get_server_config(server_id)
        server_name = server.split(" (ID:")[0] if " (ID:" in server else "Unknown Server"
        
        # Update settings if provided
        updated = False
        changes = []
        
        if auto_shutdown is not None:
            config.auto_shutdown_enabled = auto_shutdown
            changes.append(f"Auto-shutdown: {'✅ Enabled' if auto_shutdown else '❌ Disabled'}")
            updated = True
        
        if idle_timeout is not None:
            config.idle_timeout_minutes = idle_timeout
            changes.append(f"Idle timeout: {idle_timeout} minutes")
            updated = True
        
        if always_online is not None:
            config.always_online = always_online
            changes.append(f"Always online: {'✅ Yes' if always_online else '❌ No'}")
            updated = True
        
        # Save changes
        if updated:
            await self.automation_db.update_server_config(config)
        
        # Create response embed
        embed = nextcord.Embed(
            title="🤖 Server Automation Settings",
            color=0x00ff00 if updated else 0x0099ff,
            timestamp=interaction.created_at
        )
        
        embed.add_field(
            name="Server",
            value=server_name,
            inline=False
        )
        
        # Current settings
        status_icon = "🟢" if config.auto_shutdown_enabled and not config.always_online else "🔴"
        embed.add_field(
            name="🔧 Current Settings",
            value=f"**Auto-shutdown:** {'✅ Enabled' if config.auto_shutdown_enabled else '❌ Disabled'}\n"
                  f"**Idle timeout:** {config.idle_timeout_minutes} minutes\n"
                  f"**Always online:** {'✅ Yes' if config.always_online else '❌ No'}\n"
                  f"**Status:** {status_icon} {'Active' if config.auto_shutdown_enabled and not config.always_online else 'Inactive'}",
            inline=False
        )
        
        if changes:
            embed.add_field(
                name="✅ Changes Applied",
                value="\n".join(changes),
                inline=False
            )
        
        # Add helpful notes
        if config.always_online:
            embed.add_field(
                name="ℹ️ Note",
                value="Always online is enabled - this server will never auto-shutdown regardless of player count.",
                inline=False
            )
        elif config.auto_shutdown_enabled:
            embed.add_field(
                name="ℹ️ How it works",
                value=f"Server will automatically stop after {config.idle_timeout_minutes} minutes with 0 players online. "
                      f"Servers with active players are protected from shutdown.",
                inline=False
            )
        
        await interaction.followup.send(embed=embed)
    
    @automation_config.on_autocomplete("server")
    async def automation_server_autocomplete(self, interaction: nextcord.Interaction, current: str):
        """Autocomplete for server selection in automation config"""
        try:
            if not self.crafty_available:
                choices = ["Crafty Controller not available"]
            else:
                choices = await self._get_server_choices(current)
                if not choices:
                    choices = ["No servers found"]
            
            await interaction.response.send_autocomplete(choices)
        except Exception as e:
            logger.error(f"Error in automation autocomplete: {e}")
            try:
                await interaction.response.send_autocomplete(["Error loading servers"])
            except:
                pass

    @conditional_slash_command(
        name="crafty_automation_status",
        description="View automation status for all servers",
        guild_ids=[GUILD_ID]
    )
    async def automation_status(self, interaction: nextcord.Interaction):
        """View automation status for all servers"""
        await interaction.response.defer()
        
        if not await self._check_crafty_available(interaction):
            return
        
        # Get all servers with automation configured
        all_configs = []
        if self._servers_cache:
            for server_id in self._servers_cache.keys():
                config = await self.automation_db.get_server_config(server_id)
                if config.auto_shutdown_enabled or config.always_online:
                    all_configs.append(config)
        
        embed = nextcord.Embed(
            title="🤖 Server Automation Overview",
            color=0x0099ff,
            timestamp=interaction.created_at
        )
        
        if not all_configs:
            embed.description = "No servers have automation configured."
            embed.add_field(
                name="💡 Getting Started",
                value="Use `/crafty_automation` to configure auto-shutdown for your servers!",
                inline=False
            )
        else:
            active_count = sum(1 for c in all_configs if c.auto_shutdown_enabled and not c.always_online)
            always_on_count = sum(1 for c in all_configs if c.always_online)
            
            embed.description = f"**Active:** {active_count} servers • **Always Online:** {always_on_count} servers"
            
            for config in all_configs[:10]:  # Limit to 10 to avoid embed limits
                server_info = self._servers_cache.get(config.server_id, {})
                server_name = server_info.get("server_name", f"Server {config.server_id}")
                
                if config.always_online:
                    status = "🟡 Always Online"
                elif config.auto_shutdown_enabled:
                    status = f"🟢 Auto-shutdown ({config.idle_timeout_minutes}m)"
                else:
                    status = "🔴 Disabled"
                
                embed.add_field(
                    name=server_name,
                    value=status,
                    inline=True
                )
        
        await interaction.followup.send(embed=embed)

    # Parent command for the /crafty command group
    @nextcord.slash_command(name="crafty", description="Minecraft server management commands", guild_ids=[GUILD_ID])
    async def crafty_parent(self, interaction: nextcord.Interaction):
        """Parent command for Crafty Controller - use subcommands"""
        pass

    async def list_servers(self, interaction: nextcord.Interaction):
        """List all available servers"""
        await interaction.response.defer()
        
        if not await self._check_crafty_available(interaction):
            return
        
        if not await self._refresh_servers_cache(force=True):
            await interaction.followup.send("❌ Failed to connect to Crafty Controller", ephemeral=True)
            return
        
        if not self._servers_cache:
            await interaction.followup.send("No servers found on Crafty Controller")
            return
        
        embed = nextcord.Embed(
            title="🎮 Available Minecraft Servers",
            color=0x00ff00,
            timestamp=interaction.created_at
        )
        
        # Get stats for each server to show versions and status
        for server_id, server in self._servers_cache.items():
            name = server.get("server_name", f"Server {server_id}")
            
            # Get creation date from server info
            created_date = "Unknown"
            if server.get("created"):
                created_date = self._format_creation_date(server["created"])
            
            # Get server stats to show version and status
            stats = await self.crafty_api.get_server_stats(server_id)
            if stats:
                running = stats.get("running", False)
                status_icon = "🟢" if running else "🔴"
                status_text = "Online" if running else "Offline"
                
                version = format_server_version(stats)
                players = format_player_count(stats)
                
                # Calculate uptime if server is running
                uptime_info = ""
                if running and stats.get("started"):
                    uptime = self._calculate_uptime(stats["started"])
                    uptime_info = f"\n**Uptime:** {uptime}"
                
                embed.add_field(
                    name=f"{status_icon} {name}",
                    value=f"**Version:** {version}\n**Players:** {players}\n**Created:** {created_date}{uptime_info}",
                    inline=True
                )
            else:
                # Fallback if stats unavailable
                server_type = server.get("type", "unknown")
                embed.add_field(
                    name=f"❓ {name}",
                    value=f"**Type:** {server_type}\n**Created:** {created_date}\n**Status:** Unknown",
                    inline=True
                )
        
        embed.set_footer(text="Use /crafty status <server> to see detailed information")
        await interaction.followup.send(embed=embed)
    
    async def server_status(
        self,
        interaction: nextcord.Interaction,
        server: str
    ):
        """Get server status and statistics"""
        await interaction.response.defer()
        
        if not await self._check_crafty_available(interaction):
            return
        
        server_id = self._parse_server_choice(server)
        if not server_id:
            await interaction.followup.send("❌ Invalid server selection", ephemeral=True)
            return
        
        # Get server statistics
        stats = await self.crafty_api.get_server_stats(server_id)
        if not stats:
            await interaction.followup.send("❌ Failed to get server statistics", ephemeral=True)
            return
        
        embed = nextcord.Embed(
            title="📊 Server Status",
            color=0x00ff00 if stats.get("running") else 0xff0000,
            timestamp=interaction.created_at
        )
        
        # Format and add server stats
        stats_text = self.crafty_api.format_server_stats(stats)
        embed.description = stats_text
        
        # Add additional fields
        if stats.get("running"):
            server_address = format_crafty_server_address(stats)

            embed.add_field(
                name="🌍 Connection Info",
                value=f"**Server Address:**\n```{server_address}```",
                inline=False
            )
            
            # Add player list if there are players online
            players_data = stats.get("players", [])
            if players_data and len(players_data) > 0:
                try:
                    import json
                    if isinstance(players_data, str):
                        players_list = json.loads(players_data)
                    else:
                        players_list = players_data
                    
                    if players_list:
                        player_names = [player.get("name", "Unknown") for player in players_list]
                        embed.add_field(
                            name="� Online Players",
                            value=", ".join(player_names[:10]) + ("..." if len(player_names) > 10 else ""),
                            inline=False
                        )
                except:
                    pass  # Skip if we can't parse player data
        
        await interaction.followup.send(embed=embed)
    

    
    async def start_server(
        self,
        interaction: nextcord.Interaction,
        server: str
    ):
        """Start a server"""
        await interaction.response.defer()
        
        server_id = self._parse_server_choice(server)
        if not server_id:
            await interaction.followup.send("❌ Invalid server selection", ephemeral=True)
            return
        
        # Check current status first
        stats = await self.crafty_api.get_server_stats(server_id)
        if crafty_server_is_running(stats):
            server_name = crafty_server_name(stats, server_id)
            view = StartRestartPromptView(
                self.crafty_api,
                server_id,
                server_name,
                crafty_player_count(stats),
            )
            await interaction.followup.send(
                embed=build_restart_prompt_embed(server_name),
                view=view,
                ephemeral=True,
            )
            return
        
        success = await self.crafty_api.start_server(server_id)
        if success:
            server_name = crafty_server_name(stats, server_id)
            embed = nextcord.Embed(
                title="🚀 Server Starting",
                description=f"**{server_name}** is now starting up...\n\nIt may take a few minutes to fully start.",
                color=0x00ff00,
                timestamp=interaction.created_at
            )
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send("❌ Failed to start server. Check Crafty Controller logs.", ephemeral=True)
    

    
    async def stop_server(
        self,
        interaction: nextcord.Interaction,
        server: str
    ):
        """Stop a server"""
        await interaction.response.defer()
        
        server_id = self._parse_server_choice(server)
        if not server_id:
            await interaction.followup.send("❌ Invalid server selection", ephemeral=True)
            return
        
        # Check current status first
        stats = await self.crafty_api.get_server_stats(server_id)
        if stats and not stats.get("running"):
            await interaction.followup.send("⚠️ Server is already stopped!", ephemeral=True)
            return
        
        # Check for active players (protection)
        player_count = stats.get("online", 0) if stats else 0
        if player_count > 0:
            embed = nextcord.Embed(
                title="🛡️ Player Protection Active",
                description=f"Cannot stop server with **{player_count} active player(s)** online.\n\n"
                           f"Please wait for players to disconnect or use `/crafty_command` to warn them first.",
                color=0xff9900,
                timestamp=interaction.created_at
            )
            embed.add_field(
                name="💡 Alternative",
                value="Use `/crafty_command <server> say Server will restart in 5 minutes` to notify players.",
                inline=False
            )
            await interaction.followup.send(embed=embed)
            return
        
        success = await self.crafty_api.stop_server(server_id)
        if success:
            server_name = stats.get("server_id", {}).get("server_name", f"Server {server_id}") if stats else f"Server {server_id}"
            embed = nextcord.Embed(
                title="🛑 Server Stopping",
                description=f"**{server_name}** is now shutting down gracefully...",
                color=0xff9900,
                timestamp=interaction.created_at
            )
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send("❌ Failed to stop server. Check Crafty Controller logs.", ephemeral=True)
    

    
    async def backup_server(
        self,
        interaction: nextcord.Interaction,
        server: str
    ):
        """Create a server backup"""
        await interaction.response.defer()
        
        server_id = self._parse_server_choice(server)
        if not server_id:
            await interaction.followup.send("❌ Invalid server selection", ephemeral=True)
            return
        
        snapshot = await self.crafty_api.snapshot_backup_state(server_id)
        success = await self.crafty_api.backup_server(server_id)
        if success:
            stats = await self.crafty_api.get_server_stats(server_id)
            server_name = stats.get("server_id", {}).get("server_name", f"Server {server_id}") if stats else f"Server {server_id}"
            
            embed = nextcord.Embed(
                title="💾 Backup Started",
                description=f"Creating backup for **{server_name}**...\n\nThis may take several minutes depending on world size.",
                color=0x9900ff,
                timestamp=interaction.created_at
            )
            await interaction.followup.send(embed=embed)
            asyncio.create_task(
                self._notify_backup_finished(interaction, server_id, server_name, snapshot)
            )
        else:
            await interaction.followup.send("❌ Failed to start backup. Check Crafty Controller logs.", ephemeral=True)

    async def _notify_backup_finished(
        self,
        interaction: nextcord.Interaction,
        server_id: str,
        server_name: str,
        snapshot: Optional[dict],
    ):
        """Send a follow-up when Crafty finishes, fails, or the watch window ends."""
        try:
            if not snapshot or not snapshot.get("backup_id"):
                await interaction.followup.send(
                    embed=nextcord.Embed(
                        title="💾 Backup Still Running",
                        description=(
                            f"Backup for **{server_name}** was started, but completion "
                            "could not be confirmed from Crafty."
                        ),
                        color=0xffaa00,
                    )
                )
                return

            result = await self.crafty_api.wait_for_backup(
                server_id,
                snapshot["backup_id"],
                snapshot.get("files") or set(),
            )
            if result["result"] == "completed":
                filename = result.get("file") or "backup archive"
                embed = nextcord.Embed(
                    title="✅ Backup Complete",
                    description=f"Backup for **{server_name}** finished.\n\n`{filename}`",
                    color=0x00ff00,
                )
            elif result["result"] == "failed":
                embed = nextcord.Embed(
                    title="❌ Backup Failed",
                    description=(
                        f"Backup for **{server_name}** failed.\n\n"
                        f"{result.get('message') or 'Check Crafty Controller logs.'}"
                    ),
                    color=0xff0000,
                )
            else:
                embed = nextcord.Embed(
                    title="💾 Backup Still Running",
                    description=(
                        f"Backup for **{server_name}** is still running. "
                        "Crafty will keep working after this Discord follow-up window ends."
                    ),
                    color=0xffaa00,
                )
            await interaction.followup.send(embed=embed)
        except Exception as e:
            logger.error(f"Failed to send backup completion follow-up: {e}")
    

    
    async def send_command(
        self,
        interaction: nextcord.Interaction,
        server: str,
        command: str
    ):
        """Send a command to the server console"""
        await interaction.response.defer()
        
        server_id = self._parse_server_choice(server)
        if not server_id:
            await interaction.followup.send("❌ Invalid server selection", ephemeral=True)
            return
        
        # Check if server is running
        stats = await self.crafty_api.get_server_stats(server_id)
        if not stats or not stats.get("running"):
            await interaction.followup.send("❌ Server must be running to send commands!", ephemeral=True)
            return
        
        # Remove leading slash if present
        command = command.lstrip('/')
        
        success = await self.crafty_api.send_command(server_id, command)
        if success:
            server_name = stats.get("server_id", {}).get("server_name", f"Server {server_id}")
            embed = nextcord.Embed(
                title="📡 Command Sent",
                description=f"Sent command to **{server_name}**:\n`{command}`",
                color=0x00ff00,
                timestamp=interaction.created_at
            )
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send("❌ Failed to send command. Check if server is running.", ephemeral=True)

    async def _apply_whitelist_one_server(
        self, server_id: str, usernames: List[str]
    ) -> Tuple[str, str]:
        """Turn whitelist on and add every shared name on one running server."""
        stats = await self.crafty_api.get_server_stats(server_id)
        default_name = self._servers_cache.get(server_id, {}).get("server_name", f"Server {server_id}")
        if stats:
            server_name = stats.get("server_id", {}).get("server_name", default_name)
        else:
            server_name = default_name
        if not stats or not stats.get("running"):
            return server_name, "⏭️ Skipped (offline)"

        parts: List[str] = []
        ok = await self.crafty_api.send_command(server_id, "whitelist on")
        if not ok:
            return server_name, "❌ `whitelist on` failed"
        parts.append("`whitelist on` sent")
        if not usernames:
            return server_name, parts[0] + " — no names in DB to add"

        failed = [u for u in usernames if not await self.crafty_api.send_command(server_id, f"whitelist add {u}")]
        if failed:
            parts.append(f"⚠️ add failed: {', '.join(f'`{x}`' for x in failed)}")
        else:
            parts.append(f"✅ {len(usernames)}× whitelist add")
        return server_name, " — ".join(parts)

    async def build_whitelist_apply_embed(self) -> nextcord.Embed:
        """Push the shared whitelist to running servers and return a result embed."""
        if not await self._refresh_servers_cache(force=True):
            return nextcord.Embed(
                title="🛡️ Whitelist apply",
                description="❌ Failed to refresh servers from Crafty.",
                color=0xFF0000,
            )
        usernames = await self.automation_db.list_whitelist_usernames()
        server_ids = list(self._servers_cache.keys())
        tasks = [self._apply_whitelist_one_server(sid, usernames) for sid in server_ids]
        raw = await asyncio.gather(*tasks, return_exceptions=True)
        lines: List[str] = []
        for item in raw:
            if isinstance(item, BaseException):
                logger.error(
                    "whitelist apply task failed: %s",
                    item,
                    exc_info=(type(item), item, item.__traceback__),
                )
                lines.append(f"❌ Error: {item!s}")
                continue
            sname, msg = item
            lines.append(f"**{sname}** — {msg}")
        body = "\n".join(lines) if lines else "_No servers in Crafty._"
        if len(body) > 3800:
            body = body[:3797] + "…"
        return nextcord.Embed(
            title="🛡️ Whitelist apply",
            description=body,
            color=0x00FF99,
        )


    # /crafty subcommands - cleaner structure without prefixes
    
    @crafty_parent.subcommand(name="servers", description="List all available Minecraft servers")
    async def crafty_servers_sub(self, interaction: nextcord.Interaction):
        """List all available servers"""
        await self.list_servers(interaction)
    
    @crafty_parent.subcommand(
        name="start",
        description="Start a Minecraft server, or restart it if it is already running",
    )
    async def crafty_start_sub(
        self,
        interaction: nextcord.Interaction,
        server: str = SlashOption(description="Select a server to start or restart", autocomplete=True, required=True)
    ):
        """Start a server, or offer a restart when it is already running"""
        await self.start_server(interaction, server)
    
    @crafty_start_sub.on_autocomplete("server")
    async def crafty_start_autocomplete(self, interaction: nextcord.Interaction, current: str):
        choices = await self._get_server_choices(current)
        await interaction.response.send_autocomplete(choices)
        
    @crafty_parent.subcommand(name="stop", description="Stop a Minecraft server")
    async def crafty_stop_sub(
        self,
        interaction: nextcord.Interaction,
        server: str = SlashOption(description="Select a server to stop", autocomplete=True, required=True)
    ):
        """Stop a server"""
        await self.stop_server(interaction, server)
        
    @crafty_stop_sub.on_autocomplete("server")
    async def crafty_stop_autocomplete(self, interaction: nextcord.Interaction, current: str):
        choices = await self._get_server_choices(current)
        await interaction.response.send_autocomplete(choices)
        
    @crafty_parent.subcommand(name="status", description="Get server status and statistics")
    async def crafty_status_sub(
        self,
        interaction: nextcord.Interaction,
        server: str = SlashOption(description="Select a server to check", autocomplete=True, required=True)
    ):
        """Get server status"""
        await self.server_status(interaction, server)
        
    @crafty_status_sub.on_autocomplete("server")
    async def crafty_status_autocomplete(self, interaction: nextcord.Interaction, current: str):
        choices = await self._get_server_choices(current)
        await interaction.response.send_autocomplete(choices)
        
    @crafty_parent.subcommand(name="backup", description="Create a server backup")
    async def crafty_backup_sub(
        self,
        interaction: nextcord.Interaction,
        server: str = SlashOption(description="Select a server to backup", autocomplete=True, required=True)
    ):
        """Create a server backup"""
        await self.backup_server(interaction, server)
        
    @crafty_backup_sub.on_autocomplete("server")
    async def crafty_backup_autocomplete(self, interaction: nextcord.Interaction, current: str):
        choices = await self._get_server_choices(current)
        await interaction.response.send_autocomplete(choices)
        
    @crafty_parent.subcommand(name="command", description="Send a command to server console (Admin only)")
    async def crafty_command_sub(
        self,
        interaction: nextcord.Interaction,
        server: str = SlashOption(description="Select a server", autocomplete=True, required=True),
        cmd: str = SlashOption(description="Command to send (without leading slash)", required=True)
    ):
        """Send a command to server console (Admin only)"""
        # Check admin permissions
        if not isinstance(interaction.user, nextcord.Member) or not is_bot_admin(interaction.user):
            await interaction.response.send_message("❌ You need bot admin permissions to use this command.", ephemeral=True)
            return
        await self.send_command(interaction, server, cmd)
        
    @crafty_command_sub.on_autocomplete("server")
    async def crafty_command_autocomplete(self, interaction: nextcord.Interaction, current: str):
        choices = await self._get_server_choices(current)
        await interaction.response.send_autocomplete(choices)

    @crafty_parent.subcommand(
        name="whitelist",
        description="Open the shared whitelist panel",
    )
    async def crafty_whitelist(self, interaction: nextcord.Interaction):
        """Open an ephemeral panel for the shared Java whitelist."""
        await interaction.response.defer(ephemeral=True)
        if not await self._check_crafty_available(interaction):
            return
        if not self.automation_db:
            await interaction.followup.send("❌ Crafty database not available.", ephemeral=True)
            return
        names = await self.automation_db.list_whitelist_usernames()
        view = WhitelistPanelView(self, interaction.user.id, names)
        await interaction.followup.send(embed=view.panel_embed(), view=view, ephemeral=True)

    # Conditional automation subcommands - only available when enabled
    def add_automation_subcommands(self):
        """Add automation subcommands if they are enabled"""
        if admin_command_manager.is_command_enabled("CraftyController", "automation_config"):
            
            @self.crafty_parent.subcommand(name="automation", description="Configure server automation settings")
            async def crafty_automation_sub(
                self,
                interaction: nextcord.Interaction,
                server: str = SlashOption(description="Select a server", autocomplete=True, required=True),
                auto_shutdown: bool = SlashOption(description="Enable auto-shutdown when no players", required=False, default=None),
                idle_timeout: int = SlashOption(description="Minutes of 0 players before shutdown (5-180, default: 10)", required=False, default=None, min_value=5, max_value=180),
                always_online: bool = SlashOption(description="Keep server online 24/7 (overrides auto-shutdown)", required=False, default=None)
            ):
                """Configure automation settings for a server"""
                await self.automation_config(interaction, server, auto_shutdown, idle_timeout, always_online)
            
            @crafty_automation_sub.on_autocomplete("server")
            async def crafty_automation_autocomplete(self, interaction: nextcord.Interaction, current: str):
                choices = await self._get_server_choices(current)
                await interaction.response.send_autocomplete(choices)
        
        if admin_command_manager.is_command_enabled("CraftyController", "automation_status"):
            
            @self.crafty_parent.subcommand(name="automation-status", description="View automation status for all servers")
            async def crafty_automation_status_sub(self, interaction: nextcord.Interaction):
                """View automation status for all servers"""
                await self.automation_status(interaction)

def setup(bot):
    bot.add_cog(CraftyController(bot))