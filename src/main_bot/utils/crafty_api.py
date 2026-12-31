import aiohttp
import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Optional, Dict, List, Any, Set

logger = logging.getLogger(__name__)

# Display cap for Discord embeds. Crafty often reports max=0 while a server is offline.
DISPLAY_MAX_PLAYERS = 20
_FALSEY_VERSIONS = {"", "false", "none", "unknown", "null"}
_NEW_MC_VERSION_RE = re.compile(r"(?<![\d.])(\d{2}\.\d+\.\d+)(?:\.\d+)?")
_LEGACY_MC_VERSION_RE = re.compile(r"(?<![\d.])(1\.\d+(?:\.\d+)?)")

# Crafty Controller 4 still serves API v2. These suffixes are not part of the origin.
_CRAFTY_API_SUFFIXES = ("/api/v2", "/api/v4", "/api")


def normalize_crafty_base_url(base_url: str) -> str:
    """
    Return the Crafty origin. The client always appends /api/v2.

    Accepts values that accidentally include a trailing slash or API path,
    such as https://crafty.example.com/api/v2.
    """
    url = (base_url or "").strip().rstrip("/")
    lowered = url.lower()
    for suffix in _CRAFTY_API_SUFFIXES:
        if lowered.endswith(suffix):
            stripped = url[: -len(suffix)].rstrip("/")
            logger.warning(
                "CRAFTY_BASE_URL included %s; using origin %s",
                suffix,
                stripped,
            )
            return stripped
    return url


def format_memory(mem: Any) -> str:
    """Format Crafty memory usage as MB or GB."""
    if mem is None or mem == "":
        return "Unknown"
    if isinstance(mem, str) and any(unit in mem.upper() for unit in ("KB", "MB", "GB", "TB")):
        return mem
    try:
        value = float(mem)
    except (TypeError, ValueError):
        return str(mem)
    if value <= 0:
        return "0MB"
    gib = value / (1024 ** 3)
    if gib >= 1:
        return f"{gib:.1f}GB"
    mib = value / (1024 ** 2)
    if mib >= 1:
        return f"{mib:.0f}MB"
    kib = value / 1024
    return f"{kib:.0f}KB"


def infer_minecraft_version_from_executable(executable: Any) -> Optional[str]:
    """Best-effort Minecraft version from a Crafty jar/executable path."""
    text = str(executable or "")
    if not text:
        return None
    # Prefer classic 1.x versions so Forge loader numbers like 40.3.11 are ignored.
    match = _LEGACY_MC_VERSION_RE.search(text)
    if match:
        return match.group(1)
    match = _NEW_MC_VERSION_RE.search(text)
    if match:
        return match.group(1)
    return None


def format_server_version(stats_data: Dict) -> str:
    """
    Return the Minecraft version for display.

    Crafty fills stats.version from the live server ping. When that ping has no
    version, the API returns the string \"False\".
    """
    raw = stats_data.get("version")
    if raw not in (None, False):
        text = str(raw).strip()
        if text.lower() not in _FALSEY_VERSIONS:
            return text

    server_info = stats_data.get("server_id") or {}
    executable = ""
    if isinstance(server_info, dict):
        executable = server_info.get("executable") or ""
    inferred = infer_minecraft_version_from_executable(executable)
    return inferred or "Unknown"


def format_player_count(stats_data: Dict) -> str:
    """Show online players against the Discord display cap of 20."""
    try:
        online = int(stats_data.get("online") or 0)
    except (TypeError, ValueError):
        online = 0
    return f"{online}/{DISPLAY_MAX_PLAYERS}"


def parse_backup_status(raw: Any) -> Dict[str, str]:
    """Parse Crafty's backup status JSON string or object."""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {"status": raw, "message": ""}
    if isinstance(data, dict):
        return {
            "status": str(data.get("status") or "Unknown"),
            "message": str(data.get("message") or ""),
        }
    return {"status": "Unknown", "message": ""}


def pick_default_backup_config(configs: Any) -> Optional[Dict[str, Any]]:
    """Pick the default enabled backup policy from Crafty's config map."""
    if not isinstance(configs, dict):
        return None
    items = [value for value in configs.values() if isinstance(value, dict)]
    if not items:
        return None
    for item in items:
        if item.get("default") and item.get("enabled", True):
            return item
    for item in items:
        if item.get("enabled", True):
            return item
    return items[0]


def backup_archive_names(files_payload: Any) -> Set[str]:
    """Return backup archive basenames from Crafty's files payload."""
    names: Set[str] = set()
    if not isinstance(files_payload, dict):
        return names
    for path in files_payload.get("backups") or []:
        if path:
            names.add(Path(str(path)).name)
    return names


class CraftyAPI:
    """
    Async wrapper for Crafty Controller API v2.
    Authenticates with a Crafty API key as a Bearer token.
    """

    def __init__(self, base_url: str, api_key: str):
        """
        Initialize the Crafty API client

        Args:
            base_url: Crafty origin (e.g., "https://crafty.example.com")
            api_key: Crafty API key from Profile → API Keys
        """
        self.base_url = normalize_crafty_base_url(base_url)
        self.api_url = f"{self.base_url}/api/v2"
        self.api_key = (api_key or "").strip()
        self.token = self.api_key
        self._session = None
    
    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session"""
        if self._session is None or self._session.closed:
            # Use proper SSL for production domains, disable for local development
            ssl_verify = not (self.base_url.startswith("https://192.168.") or 
                            self.base_url.startswith("https://10.") or
                            self.base_url.startswith("https://localhost"))
            
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                connector=aiohttp.TCPConnector(ssl=ssl_verify)
            )
        return self._session
    
    async def close(self):
        """Close the aiohttp session"""
        if self._session and not self._session.closed:
            await self._session.close()
    
    def _auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def _response_excerpt(self, response: aiohttp.ClientResponse) -> str:
        try:
            text = await response.text()
        except Exception:
            return ""
        return text[:300]

    async def _ensure_authenticated(self) -> bool:
        """
        Crafty API keys are sent as Bearer tokens on each request.
        Returns True if an API key is configured, False otherwise.
        """
        if self.token:
            return True
        logger.error("Crafty API key is missing; set CRAFTY_API_KEY")
        return False
    
    async def _make_request(self, method: str, endpoint: str, data: Dict = None) -> Optional[Dict]:
        """
        Make an authenticated request to the Crafty API
        
        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint (without /api/v2 prefix)
            data: Optional data to send
            
        Returns:
            Response data or None if failed
        """
        if not await self._ensure_authenticated():
            return None
        
        try:
            session = await self._get_session()
            headers = self._auth_headers()
            url = f"{self.api_url}{endpoint}"
            
            async with session.request(method, url, json=data, headers=headers) as response:
                if response.status == 200:
                    response_data = await response.json()
                    if response_data.get("status") == "ok":
                        return response_data.get("data")
                    else:
                        logger.error(f"API request failed: {response_data}")
                        return None
                else:
                    excerpt = await self._response_excerpt(response)
                    logger.error(
                        "API request failed with status %s: %s",
                        response.status,
                        excerpt,
                    )
                    return None
                    
        except Exception as e:
            logger.error(f"API request error: {e}")
            return None

    async def _make_raw_request(self, method: str, endpoint: str) -> Optional[Any]:
        """
        Call a Crafty endpoint that returns bare JSON instead of {status, data}.
        Backup routes use this shape.
        """
        if not await self._ensure_authenticated():
            return None

        try:
            session = await self._get_session()
            headers = self._auth_headers()
            url = f"{self.api_url}{endpoint}"
            async with session.request(method, url, headers=headers) as response:
                if response.status == 200:
                    return await response.json()
                excerpt = await self._response_excerpt(response)
                logger.error(
                    "API request failed with status %s: %s",
                    response.status,
                    excerpt,
                )
                return None
        except Exception as e:
            logger.error(f"API request error: {e}")
            return None

    async def _make_action_request(self, endpoint: str, data: Dict = None) -> bool:
        """
        Make an authenticated action request to the Crafty API
        For server actions, we only care about the status, not the data
        
        Args:
            endpoint: API endpoint (without /api/v2 prefix)
            data: Optional data to send
            
        Returns:
            True if successful (status == "ok"), False otherwise
        """
        if not await self._ensure_authenticated():
            return False
        
        try:
            session = await self._get_session()
            headers = self._auth_headers()
            url = f"{self.api_url}{endpoint}"
            
            async with session.post(url, json=data, headers=headers) as response:
                if response.status == 200:
                    response_data = await response.json()
                    success = response_data.get("status") == "ok"
                    logger.info(f"Action request to {endpoint}: status={response_data.get('status')}, success={success}")
                    return success
                else:
                    excerpt = await self._response_excerpt(response)
                    logger.error(
                        "Action request failed with status %s: %s",
                        response.status,
                        excerpt,
                    )
                    return False
                    
        except Exception as e:
            logger.error(f"Action request error: {e}")
            return False
    
    async def get_servers(self) -> Optional[List[Dict]]:
        """Get list of all servers"""
        return await self._make_request("GET", "/servers")
    
    async def get_server(self, server_id: str) -> Optional[Dict]:
        """Get detailed information about a specific server"""
        return await self._make_request("GET", f"/servers/{server_id}")
    
    async def get_server_stats(self, server_id: str) -> Optional[Dict]:
        """Get server statistics"""
        return await self._make_request("GET", f"/servers/{server_id}/stats")
    
    async def get_server_public_data(self, server_id: str) -> Optional[Dict]:
        """Get server public data (less detailed)"""
        return await self._make_request("GET", f"/servers/{server_id}/public")
    
    async def start_server(self, server_id: str) -> bool:
        """Start a server"""
        return await self._make_action_request(f"/servers/{server_id}/action/start_server")
    
    async def stop_server(self, server_id: str) -> bool:
        """Stop a server"""
        return await self._make_action_request(f"/servers/{server_id}/action/stop_server")
    
    async def restart_server(self, server_id: str) -> bool:
        """Restart a server"""
        return await self._make_action_request(f"/servers/{server_id}/action/restart_server")
    
    async def kill_server(self, server_id: str) -> bool:
        """Force kill a server"""
        return await self._make_action_request(f"/servers/{server_id}/action/kill_server")
    
    async def backup_server(self, server_id: str) -> bool:
        """Create a backup of the server"""
        return await self._make_action_request(f"/servers/{server_id}/action/backup_server")

    async def get_backup_configs(self, server_id: str) -> Optional[Dict[str, Any]]:
        """Return Crafty backup policies for a server, keyed by backup ID."""
        data = await self._make_raw_request("GET", f"/servers/{server_id}/backups")
        return data if isinstance(data, dict) else None

    async def get_backup_config(self, server_id: str, backup_id: str) -> Optional[Dict[str, Any]]:
        """Return one Crafty backup policy, including its current status."""
        data = await self._make_raw_request(
            "GET", f"/servers/{server_id}/backups/backup/{backup_id}"
        )
        return data if isinstance(data, dict) else None

    async def get_backup_files(self, server_id: str, backup_id: str) -> Optional[Dict[str, Any]]:
        """Return the archive files for one Crafty backup policy."""
        data = await self._make_raw_request(
            "GET", f"/servers/{server_id}/backups/backup/{backup_id}/files"
        )
        return data if isinstance(data, dict) else None

    async def snapshot_backup_state(self, server_id: str) -> Optional[Dict[str, Any]]:
        """Capture the default backup policy and current archive names."""
        configs = await self.get_backup_configs(server_id)
        config = pick_default_backup_config(configs)
        if not config or not config.get("backup_id"):
            return None
        backup_id = str(config["backup_id"])
        files = await self.get_backup_files(server_id, backup_id)
        if files is None:
            return None
        return {
            "backup_id": backup_id,
            "files": backup_archive_names(files),
        }

    async def wait_for_backup(
        self,
        server_id: str,
        backup_id: str,
        previous_files: Set[str],
        timeout_sec: float = 12 * 60,
        poll_sec: float = 3,
    ) -> Dict[str, Any]:
        """
        Poll Crafty until a new backup archive appears, the job fails, or time runs out.

        Discord interaction follow-ups expire after 15 minutes, so the default
        timeout stays inside that window.
        """
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while asyncio.get_running_loop().time() < deadline:
            config = await self.get_backup_config(server_id, backup_id)
            status = parse_backup_status((config or {}).get("status"))
            if status["status"].lower() == "failed":
                return {
                    "result": "failed",
                    "file": None,
                    "message": status["message"] or "Crafty reported a backup failure.",
                }

            files = backup_archive_names(await self.get_backup_files(server_id, backup_id))
            new_files = sorted(files - set(previous_files or []))
            if new_files:
                return {
                    "result": "completed",
                    "file": new_files[-1],
                    "message": "",
                }

            await asyncio.sleep(poll_sec)

        return {
            "result": "timeout",
            "file": None,
            "message": "The backup is still running.",
        }
    
    async def send_command(self, server_id: str, command: str) -> bool:
        """
        Send a command to the server console
        
        Args:
            server_id: ID of the server
            command: Command to send (without leading slash)
        """
        # Based on API docs, the command is sent as plain text in the request body
        if not await self._ensure_authenticated():
            return False
        
        try:
            session = await self._get_session()
            headers = self._auth_headers()
            url = f"{self.api_url}/servers/{server_id}/stdin"
            
            async with session.post(url, data=command, headers=headers) as response:
                if response.status == 200:
                    response_data = await response.json()
                    return response_data.get("status") == "ok"
                else:
                    excerpt = await self._response_excerpt(response)
                    logger.error(
                        "Command send failed with status %s: %s",
                        response.status,
                        excerpt,
                    )
                    return False
                    
        except Exception as e:
            logger.error(f"Command send error: {e}")
            return False
    
    async def get_server_logs(self, server_id: str, raw: bool = False) -> Optional[List[str]]:
        """
        Get server logs
        
        Args:
            server_id: ID of the server
            raw: Whether to get raw logs or formatted
        """
        endpoint = f"/servers/{server_id}/logs"
        if raw:
            endpoint += "?raw=true"
        
        return await self._make_request("GET", endpoint)
    
    def format_server_info(self, server_data: Dict) -> str:
        """Format server information for Discord display"""
        name = server_data.get("server_name", "Unknown")
        server_type = server_data.get("type", "unknown")
        server_id = server_data.get("server_id", "N/A")
        
        return f"**{name}** (ID: {server_id}) - Type: {server_type}"
    
    def format_server_stats(self, stats_data: Dict) -> str:
        """Format server statistics for Discord display"""
        if not stats_data:
            return "No statistics available"
        
        server_info = stats_data.get("server_id", {})
        server_name = server_info.get("server_name", "Unknown Server")
        
        running = stats_data.get("running", False)
        status = "🟢 Online" if running else "🔴 Offline"
        
        version = format_server_version(stats_data)
        mem = format_memory(stats_data.get("mem", 0))
        mem_percent = stats_data.get("mem_percent", 0)
        players = format_player_count(stats_data)
        
        world_name = stats_data.get("world_name", "Unknown")
        world_size = stats_data.get("world_size", "Unknown")
        
        stats_text = f"""**{server_name}**
{status}
**Version:** {version}
**Players:** {players}
**World:** {world_name} ({world_size})
**Memory:** {mem} ({mem_percent}%)"""
        
        if running:
            started = stats_data.get("started", "Unknown")
            stats_text += f"\n**Uptime:** Since {started}"
        
        return stats_text