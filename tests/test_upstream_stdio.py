"""stdio transport against a real subprocess (the fake MCP server)."""

from __future__ import annotations

import asyncio
import sys

import pytest

from mcp_bridge.config import ServerConfig
from mcp_bridge.upstream import StdioClient, UpstreamFailure

from helpers import stdio_config


@pytest.fixture()
async def client():
    instance = StdioClient(stdio_config())
    await instance.connect()
    yield instance
    await instance.close()


async def test_initialize_and_tools_list(client):
    tools = await client.list_tools()
    names = [tool["name"] for tool in tools]
    assert "echo" in names
    assert "delete-all" in names
    assert all(isinstance(tool.get("inputSchema"), dict) for tool in tools)


async def test_tools_list_follows_cursor_pagination():
    instance = StdioClient(stdio_config("paged", "--page-size", "2"))
    await instance.connect()
    try:
        tools = await instance.list_tools()
        assert len(tools) == len({tool["name"] for tool in tools})
        assert len(tools) >= 7
    finally:
        await instance.close()


async def test_call_tool_returns_mcp_result(client):
    result = await client.call_tool("echo", {"text": "hi"})
    assert result["content"][0] == {"type": "text", "text": "echo: hi"}
    assert result["isError"] is False


async def test_image_result_stays_raw_at_transport_level(client):
    result = await client.call_tool("picture", {})
    image = result["content"][1]
    assert image["type"] == "image"
    assert image["mimeType"] == "image/png"
    assert image["data"]


async def test_tools_list_changed_notification_fires_callback(client):
    seen = asyncio.Event()
    client.on_tools_changed = seen.set
    await client.call_tool("trigger_change", {})
    await asyncio.wait_for(seen.wait(), timeout=3)
    names = [tool["name"] for tool in await client.list_tools()]
    assert "extra" in names


async def test_request_timeout_maps_to_timeout(client):
    with pytest.raises(UpstreamFailure) as excinfo:
        await client.call_tool("slow", {"seconds": 1.5}, timeout=0.2)
    assert excinfo.value.code == "TIMEOUT"


async def test_killed_upstream_reports_unavailable():
    instance = StdioClient(stdio_config())
    await instance.connect()
    assert instance._proc is not None
    instance._proc.kill()
    await asyncio.wait_for(instance._proc.wait(), timeout=3)
    for _ in range(50):
        if not instance.connected:
            break
        await asyncio.sleep(0.02)
    with pytest.raises(UpstreamFailure) as excinfo:
        await instance.call_tool("echo", {"text": "x"})
    assert excinfo.value.code == "UNAVAILABLE"
    await instance.close()


async def test_timeout_sends_a_cancellation_notification():
    instance = StdioClient(stdio_config())
    await instance.connect()
    cancelled: list[tuple] = []

    async def capture(request_id, reason):
        cancelled.append((request_id, reason))

    instance._cancel = capture
    try:
        with pytest.raises(UpstreamFailure):
            await instance.call_tool("slow", {"seconds": 1.0}, timeout=0.1)
        assert cancelled and cancelled[0][1] == "timeout"
    finally:
        await instance.close()


async def test_missing_executable_is_unavailable():
    config = ServerConfig(name="dead", transport="stdio", command=("/definitely/not/here",))
    instance = StdioClient(config)
    with pytest.raises(UpstreamFailure) as excinfo:
        await instance.connect()
    assert excinfo.value.code == "UNAVAILABLE"
    await instance.close()


async def test_server_requests_are_answered_with_method_not_found():
    """The fake never sends one, so exercise the dispatcher directly."""
    config = ServerConfig(name="fake", transport="stdio", command=(sys.executable, "-c", "pass"))
    instance = StdioClient(config)
    sent: list[dict] = []

    async def fake_write(payload):
        sent.append(dict(payload))

    instance._write = fake_write
    instance._dispatch({"jsonrpc": "2.0", "id": 9, "method": "sampling/createMessage", "params": {}})
    await asyncio.sleep(0)
    assert sent and sent[0]["id"] == 9
    assert sent[0]["error"]["code"] == -32601
