"""Shutting down the SDK loop must reap local MCP subprocesses, not only explicit stop()."""
import asyncio

import pytest

from helpers import ClientRegistry, FakeClient, stdio_config
from mcp_bridge.manager import BridgeManager
from mcp_bridge.upstream import StdioClient


async def test_sdk_loop_cancellation_reaps_stdio_and_background_tasks():
    manager = BridgeManager([stdio_config()])
    await manager.start()
    try:
        client = manager._clients["fake"]
        proc, reader, stderr = client._proc, client._reader, client._stderr
        assert proc is not None and proc.returncode is None
        task = manager._loop_task
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=6)
        assert not manager.running and not manager._clients
        assert proc.returncode is not None and reader.done() and stderr.done()
    finally:
        await manager.stop()


async def test_cancelled_initialize_joins_the_child_before_propagating():
    client = StdioClient(stdio_config())
    entered = asyncio.Event()

    async def wait_for_reply(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    client._request = wait_for_reply
    setup = asyncio.create_task(client.connect())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        proc = client._proc
        setup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(setup, timeout=6)
        assert proc.returncode is not None and client._proc is None
    finally:
        await client.close()


async def test_cancelled_discovery_drains_every_sibling_before_closing():
    clients = {}
    probes = set()
    both_started = asyncio.Event()

    async def wait_for_tools():
        probes.add(asyncio.current_task())
        if len(probes) == 2:
            both_started.set()
        await asyncio.Event().wait()

    servers = [stdio_config("one"), stdio_config("two")]
    for server in servers:
        client = FakeClient(server)
        client.list_tools = wait_for_tools
        clients[server.name] = client
    manager = BridgeManager(servers, client_factory=ClientRegistry(clients))
    discovery = asyncio.create_task(manager.preflight())
    try:
        await asyncio.wait_for(both_started.wait(), timeout=5)
        discovery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(discovery, timeout=5)
        assert all(task.done() for task in probes)
        assert all(c.closed == 1 and not c.connected for c in clients.values())
    finally:
        for task in probes:
            task.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
        await manager.stop()


def test_sdk_runner_exit_does_not_leave_an_upstream_process():
    # The SDK calls asyncio.run; it does not explicitly call manager.stop().
    async def run():
        manager = BridgeManager([stdio_config()])
        await manager.start()
        client = manager._clients["fake"]
        assert client.connected
        return manager, client._proc, client._reader, client._stderr

    manager, process, reader, stderr = asyncio.run(run())
    assert not manager.running and not manager._clients
    assert process.returncode is not None and reader.done() and stderr.done()
