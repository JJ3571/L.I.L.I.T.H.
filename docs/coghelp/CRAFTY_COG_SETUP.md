# Crafty cog setup

This document explains the Crafty address fields and the `/crafty` slash commands.

The bot needs `CRAFTY_BASE_URL` and `CRAFTY_API_KEY`. See [CONFIGURATION.md](../CONFIGURATION.md).

## Address fields

Crafty Controller stores two different address values.

The **Server IP** field on the Config tab is the Crafty poll address. Crafty pings this address for statistics. The bot also reads this field for the join address in `/crafty status`.

The `server-ip` key in `server.properties` is the bind address. The Minecraft process listens on this address.

CAUTION: Do not put a public hostname in `server.properties` `server-ip`. The Minecraft process can fail to bind. As a result, the server can stay offline.

Leave `server-ip` blank in `server.properties`. A blank value lets the process listen on all local interfaces.

Set the public join address in the Config tab **Server IP** field. Use one hostname for each server. Examples are `vanilla.lif3gaming.gg`, `modded.lif3gaming.gg`, and `modded2.lif3gaming.gg`.

Create a DNS SRV record for each public hostname. The SRV record maps that hostname to the game port. As a result, players can join with the hostname only.

`/crafty status` shows the Config tab **Server IP** value with no port.

Crafty polls **Server IP** and the Config tab port. This poll does not use the Minecraft SRV lookup.

Note: In the current host setup, Crafty can poll the public hostname on the game port.

## Slash commands

Use the server option to select a Crafty server. Discord shows the Crafty server names.

### `/crafty servers`

This command lists each Crafty server. The list shows online status, version, player count, and creation date.

### `/crafty start`

If the server is offline, this command starts the server.

If the server is online, the bot sends an ephemeral prompt. The prompt asks if you want to restart the server. Select **Yes, restart** to continue. Select **Cancel** to leave the server online.

If players are online, a second prompt asks you to confirm the restart. A restart disconnects those players.

### `/crafty stop`

This command stops a running server.

If players are online, the bot refuses the stop. Wait until those players disconnect.

If the server is already offline, the bot reports that state.

### `/crafty status`

This command shows server statistics. The statistics include version, player count, world data, and memory use.

If the server is online, the embed also shows the join address. The join address comes from the Config tab **Server IP** field.

If players are online, the embed lists those player names.

### `/crafty backup`

This command starts a Crafty backup for the selected server. The bot later sends a follow-up message. That message reports success, failure, or a backup that is still in progress.

### `/crafty command`

This command sends a console command to a running server. Bot admin permission is necessary. Enter the command with no leading slash.

### `/crafty whitelist`

This command opens an ephemeral whitelist panel. Add a Java username, or select a stored name to remove it. Then apply the list to online servers.

### `/crafty automation`

This command is hidden until an administrator enables it. It sets auto-shutdown, idle timeout, and always-online mode for one server.

### `/crafty automation-status`

This command is hidden until an administrator enables it. It shows the automation state for each server.

See [ADMIN_COMMAND_TOGGLE.md](ADMIN_COMMAND_TOGGLE.md) for the toggle procedure.
