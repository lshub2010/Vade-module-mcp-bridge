"""HTTP transport against a real loopback server. No external network."""

from __future__ import annotations

import pytest
from dataclasses import replace

from mcp_bridge.config import ServerConfig
from mcp_bridge.upstream import HttpClient, UpstreamFailure

from helpers import http_server


def http_config(port: int, path: str = "/mcp") -> ServerConfig:
    return ServerConfig(
        name="kb",
        transport="http",
        url=f"http://127.0.0.1:{port}{path}",
        headers_env={"X-Api-Key": "MCP_FAKE_TOKEN"},
        timeout_ms=3000,
        connect_timeout_ms=3000,
    )


async def test_http_initialize_list_call_with_env_credential(monkeypatch):
    monkeypatch.setenv("MCP_FAKE_TOKEN", "tok-123")
    with http_server("--require-header", "X-Api-Key") as (port, _proc):
        client = HttpClient(http_config(port))
        await client.connect()
        try:
            tools = await client.list_tools()
            assert "delete-all" in [tool["name"] for tool in tools]
            result = await client.call_tool("echo", {"text": "over-http"})
            assert result["content"][0]["text"] == "echo: over-http"
            assert client._session_id == "fake-session-1"
        finally:
            await client.close()


async def test_http_missing_credential_maps_to_auth_failed(monkeypatch):
    monkeypatch.delenv("MCP_FAKE_TOKEN", raising=False)
    with http_server("--require-header", "X-Api-Key") as (port, _proc):
        client = HttpClient(http_config(port))
        with pytest.raises(UpstreamFailure) as excinfo:
            await client.connect()
        assert excinfo.value.code == "AUTH_FAILED"
        assert "tok-123" not in excinfo.value.message
        await client.close()


async def test_http_wrong_path_maps_to_not_found(monkeypatch):
    monkeypatch.setenv("MCP_FAKE_TOKEN", "tok-123")
    with http_server("--require-header", "X-Api-Key") as (port, _proc):
        client = HttpClient(http_config(port, "/nope"))
        with pytest.raises(UpstreamFailure) as excinfo:
            await client.connect()
        assert excinfo.value.code == "NOT_FOUND"
        await client.close()


async def test_http_timeout_maps_to_timeout(monkeypatch):
    monkeypatch.setenv("MCP_FAKE_TOKEN", "tok-123")
    with http_server() as (port, _proc):
        config = http_config(port)
        config = replace(config, timeout_ms=200)
        client = HttpClient(config)
        await client.connect()
        try:
            with pytest.raises(UpstreamFailure) as excinfo:
                await client.call_tool("slow", {"seconds": 1.0}, timeout=0.2)
            assert excinfo.value.code == "TIMEOUT"
        finally:
            await client.close()


async def test_http_cursor_pagination(monkeypatch):
    monkeypatch.setenv("MCP_FAKE_TOKEN", "tok-123")
    with http_server("--page-size", "2") as (port, _proc):
        client = HttpClient(http_config(port))
        await client.connect()
        try:
            tools = await client.list_tools()
            names = [tool["name"] for tool in tools]
            assert len(names) == len(set(names))
            assert len(names) >= 7
        finally:
            await client.close()


async def test_http_image_payload_is_returned_raw_by_transport(monkeypatch):
    monkeypatch.setenv("MCP_FAKE_TOKEN", "tok-123")
    with http_server() as (port, _proc):
        client = HttpClient(http_config(port))
        await client.connect()
        try:
            result = await client.call_tool("picture", {})
            assert result["content"][1]["type"] == "image"
            assert result["content"][1]["data"]
        finally:
            await client.close()


async def test_http_redirects_are_refused_and_do_not_replay_credentials(monkeypatch):
    monkeypatch.setenv("MCP_FAKE_TOKEN", "tok-123")
    with http_server("--require-header", "X-Api-Key") as (port, _proc):
        client = HttpClient(http_config(port, "/redirect"))
        with pytest.raises(UpstreamFailure) as excinfo:
            await client.connect()
        assert excinfo.value.code == "UNAVAILABLE"
        assert "tok-123" not in excinfo.value.message
        await client.close()


async def test_http_connects_without_credential_when_server_does_not_require_it(monkeypatch):
    monkeypatch.delenv("MCP_FAKE_TOKEN", raising=False)
    with http_server() as (port, _proc):
        config = ServerConfig(name="open", transport="http", url=f"http://127.0.0.1:{port}/mcp")
        client = HttpClient(config)
        await client.connect()
        try:
            assert "echo" in [tool["name"] for tool in await client.list_tools()]
        finally:
            await client.close()
