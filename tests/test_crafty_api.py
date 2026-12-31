"""Unit tests for Crafty API key auth and base URL normalization."""

from __future__ import annotations

from typing import Any, Dict, Optional
from unittest.mock import AsyncMock

import pytest

from main_bot.utils.crafty_api import (
    CraftyAPI,
    backup_archive_names,
    format_memory,
    format_player_count,
    format_server_version,
    infer_minecraft_version_from_executable,
    normalize_crafty_base_url,
    parse_backup_status,
    pick_default_backup_config,
)


class _FakeResponse:
    def __init__(self, status: int, payload: Optional[Dict[str, Any]] = None, text: str = ""):
        self.status = status
        self._payload = payload or {}
        self._text = text

    async def json(self) -> Dict[str, Any]:
        return self._payload

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeSession:
    def __init__(self, response: _FakeResponse):
        self.response = response
        self.calls: list[Dict[str, Any]] = []
        self.closed = False

    def request(self, method: str, url: str, json: Any = None, headers: Optional[Dict[str, str]] = None):
        self.calls.append(
            {"method": method, "url": url, "json": json, "headers": headers or {}}
        )
        return self.response

    def post(self, url: str, json: Any = None, data: Any = None, headers: Optional[Dict[str, str]] = None):
        self.calls.append(
            {
                "method": "POST",
                "url": url,
                "json": json,
                "data": data,
                "headers": headers or {},
            }
        )
        return self.response


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://crafty.example.com", "https://crafty.example.com"),
        ("https://crafty.example.com/", "https://crafty.example.com"),
        ("https://crafty.example.com/api/v2", "https://crafty.example.com"),
        ("https://crafty.example.com/api/v2/", "https://crafty.example.com"),
        ("https://crafty.example.com/api/v4", "https://crafty.example.com"),
        ("http://192.168.0.206:8000", "http://192.168.0.206:8000"),
    ],
)
def test_normalize_crafty_base_url(raw: str, expected: str) -> None:
    assert normalize_crafty_base_url(raw) == expected


def test_crafty_api_uses_normalized_origin_and_api_key() -> None:
    api = CraftyAPI("https://crafty.example.com/api/v4/", "  test-key  ")
    assert api.base_url == "https://crafty.example.com"
    assert api.api_url == "https://crafty.example.com/api/v2"
    assert api.token == "test-key"
    assert api._auth_headers() == {"Authorization": "Bearer test-key"}


@pytest.mark.asyncio
async def test_ensure_authenticated_requires_api_key() -> None:
    api = CraftyAPI("https://crafty.example.com", "")
    assert await api._ensure_authenticated() is False


@pytest.mark.asyncio
async def test_get_servers_sends_bearer_api_key_without_login() -> None:
    api = CraftyAPI("https://crafty.example.com", "panel-api-key")
    session = _FakeSession(
        _FakeResponse(200, {"status": "ok", "data": [{"server_id": "abc", "server_name": "Vanilla"}]})
    )
    api._get_session = AsyncMock(return_value=session)  # type: ignore[method-assign]

    servers = await api.get_servers()

    assert servers == [{"server_id": "abc", "server_name": "Vanilla"}]
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://crafty.example.com/api/v2/servers"
    assert call["headers"]["Authorization"] == "Bearer panel-api-key"
    assert "/auth/login" not in call["url"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (3647262720.0, "3.4GB"),
        (5250437120.0, "4.9GB"),
        (0.0, "0MB"),
        ("42.2MB", "42.2MB"),
        (512 * 1024 * 1024, "512MB"),
    ],
)
def test_format_memory(raw, expected) -> None:
    assert format_memory(raw) == expected


@pytest.mark.parametrize(
    ("executable", "expected"),
    [
        ("fabric-1.21.3.jar", "1.21.3"),
        ("forge-1.18.2-40.3.11-installer.jar", "1.18.2"),
        ("libraries/net/neoforged/neoforge/26.1.2.130/neoforge-26.1.2.130-universal.jar", "26.1.2"),
        ("server.jar", None),
    ],
)
def test_infer_minecraft_version_from_executable(executable: str, expected: str | None) -> None:
    assert infer_minecraft_version_from_executable(executable) == expected


def test_format_server_version_uses_ping_value() -> None:
    assert format_server_version({"version": "26.1.2"}) == "26.1.2"


def test_format_server_version_falls_back_when_crafty_returns_false() -> None:
    stats = {
        "version": "False",
        "server_id": {"executable": "fabric-1.21.3.jar"},
    }
    assert format_server_version(stats) == "1.21.3"


def test_format_player_count_uses_display_cap() -> None:
    assert format_player_count({"online": 0, "max": 0}) == "0/20"
    assert format_player_count({"online": 3, "max": 20}) == "3/20"


def test_format_server_stats_omits_cpu_and_formats_memory() -> None:
    api = CraftyAPI("https://crafty.example.com", "panel-api-key")
    text = api.format_server_stats(
        {
            "running": True,
            "version": "False",
            "online": 0,
            "max": 0,
            "world_name": "FTB Evolution 2",
            "world_size": "1.3GB",
            "cpu": 50.58,
            "mem": 3647262720.0,
            "mem_percent": 5.0,
            "started": "2026-12-31 21:20:39",
            "server_id": {
                "server_name": "FTB Evolution 2",
                "executable": "neoforge-26.1.2.130-universal.jar",
            },
        }
    )
    assert "**Version:** 26.1.2" in text
    assert "**Players:** 0/20" in text
    assert "**Memory:** 3.4GB (5.0%)" in text
    assert "CPU" not in text
    assert "False" not in text


def test_parse_backup_status_from_json_string() -> None:
    assert parse_backup_status('{"status": "Standby", "message": ""}') == {
        "status": "Standby",
        "message": "",
    }
    assert parse_backup_status('{"status": "Failed", "message": "disk full"}')["status"] == "Failed"


def test_pick_default_backup_config() -> None:
    configs = {
        "aaa": {"backup_id": "aaa", "default": False, "enabled": True},
        "bbb": {"backup_id": "bbb", "default": True, "enabled": True},
    }
    assert pick_default_backup_config(configs)["backup_id"] == "bbb"


def test_backup_archive_names_uses_basenames() -> None:
    payload = {
        "total": 1,
        "backups": [
            "/crafty/backups/server/policy/2026-12-31_13-25-42.zip",
        ],
    }
    assert backup_archive_names(payload) == {"2026-12-31_13-25-42.zip"}


@pytest.mark.asyncio
async def test_wait_for_backup_detects_new_archive() -> None:
    api = CraftyAPI("https://crafty.example.com", "panel-api-key")
    api.get_backup_config = AsyncMock(  # type: ignore[method-assign]
        return_value={"status": '{"status": "Standby", "message": ""}'}
    )
    api.get_backup_files = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            {"backups": ["/backups/old.zip"]},
            {"backups": ["/backups/old.zip", "/backups/new.zip"]},
        ]
    )

    result = await api.wait_for_backup(
        "server-1",
        "backup-1",
        {"old.zip"},
        timeout_sec=1,
        poll_sec=0,
    )
    assert result["result"] == "completed"
    assert result["file"] == "new.zip"


@pytest.mark.asyncio
async def test_wait_for_backup_reports_failure() -> None:
    api = CraftyAPI("https://crafty.example.com", "panel-api-key")
    api.get_backup_config = AsyncMock(  # type: ignore[method-assign]
        return_value={"status": '{"status": "Failed", "message": "disk full"}'}
    )
    api.get_backup_files = AsyncMock(return_value={"backups": []})  # type: ignore[method-assign]

    result = await api.wait_for_backup(
        "server-1",
        "backup-1",
        set(),
        timeout_sec=1,
        poll_sec=0,
    )
    assert result["result"] == "failed"
    assert result["message"] == "disk full"
