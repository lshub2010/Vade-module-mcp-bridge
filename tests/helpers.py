"""Shared test doubles: a recording logger, fake MCP clients and an applier."""

from __future__ import annotations

import copy
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping

from mcp_bridge.config import ServerConfig
from mcp_bridge.upstream import UpstreamFailure

ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVER = ROOT / "tests" / "fake_mcp_server.py"


def stdio_config(name: str = "fake", *extra: str, **overrides: Any) -> ServerConfig:
    command = (sys.executable, str(FAKE_SERVER), "--stdio", *extra)
    values: dict[str, Any] = {
        "name": name,
        "transport": "stdio",
        "command": command,
        "timeout_ms": 5000,
        "connect_timeout_ms": 5000,
    }
    values.update(overrides)
    return ServerConfig(**values)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_port(port: int, proc: subprocess.Popen[Any], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"fake HTTP server exited: {stderr[-2000:]}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.02)
    raise RuntimeError("fake HTTP server did not start in time")


@contextmanager
def http_server(*extra: str, env: Mapping[str, str] | None = None):
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(FAKE_SERVER), "--http", str(port), *extra],
        stderr=subprocess.PIPE,
        text=True,
        env=None if env is None else {**_base_env(), **dict(env)},
    )
    try:
        wait_for_port(port, proc)
        yield port, proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def _base_env() -> dict[str, str]:
    import os

    return dict(os.environ)


class RecordingLogger:
    """Minimal logger with the JsonLogger method surface."""

    def __init__(self, instance_id: str = "test") -> None:
        self.instance_id = instance_id
        self.records: list[dict[str, Any]] = []

    def emit(self, level: str, message: str, **fields: Any) -> None:
        self.records.append({"level": level, "message": message, **fields})

    def debug(self, message: str, **fields: Any) -> None:
        self.emit("debug", message, **fields)

    def info(self, message: str, **fields: Any) -> None:
        self.emit("info", message, **fields)

    def warning(self, message: str, **fields: Any) -> None:
        self.emit("warning", message, **fields)

    def error(self, message: str, **fields: Any) -> None:
        self.emit("error", message, **fields)

    def text(self) -> str:
        return "\n".join(f"{item['message']} {item}" for item in self.records)


class FakeClient:
    """An in-memory MCP client; the manager must not care it is not a socket."""

    def __init__(
        self,
        server: ServerConfig,
        tools: Iterable[Mapping[str, Any]] = (),
        *,
        fail_connect_times: int = 0,
        list_error: UpstreamFailure | None = None,
        call_error: UpstreamFailure | None = None,
        connect_delay: float = 0.0,
    ) -> None:
        self.server = server
        self.tools = [copy.deepcopy(dict(tool)) for tool in tools]
        self.fail_connect_times = fail_connect_times
        self.list_error = list_error
        self.call_error = call_error
        self.connect_delay = connect_delay
        self.connected = False
        self.connect_calls = 0
        self.closed = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.on_tools_changed: Any = None
        self.on_disconnect: Any = None

    async def connect(self) -> dict[str, Any]:
        self.connect_calls += 1
        if self.connect_delay:
            import asyncio

            await asyncio.sleep(self.connect_delay)
        if self.fail_connect_times > 0:
            self.fail_connect_times -= 1
            self.connected = False
            raise UpstreamFailure("UNAVAILABLE", f"{self.server.name}: refused")
        self.connected = True
        return {"protocolVersion": "2025-06-18"}

    async def close(self) -> None:
        self.closed += 1
        self.connected = False

    async def list_tools(self) -> list[dict[str, Any]]:
        if self.list_error is not None:
            raise self.list_error
        if not self.connected:
            raise UpstreamFailure("UNAVAILABLE", f"{self.server.name}: not connected")
        return copy.deepcopy(self.tools)

    async def call_tool(self, name: str, arguments: Mapping[str, Any], timeout: float | None = None) -> Any:
        if self.call_error is not None:
            raise self.call_error
        if not self.connected:
            raise UpstreamFailure("UNAVAILABLE", f"{self.server.name}: not connected")
        self.calls.append((name, dict(arguments)))
        return {"content": [{"type": "text", "text": f"{self.server.name}:{name}"}], "isError": False}

    def set_tools(self, tools: Iterable[Mapping[str, Any]]) -> None:
        self.tools = [copy.deepcopy(dict(tool)) for tool in tools]
        if self.on_tools_changed is not None:
            self.on_tools_changed()


class ClientRegistry:
    """client_factory that returns one stable FakeClient per upstream name."""

    def __init__(self, clients: Mapping[str, FakeClient]) -> None:
        self.clients = dict(clients)

    def __call__(self, server: ServerConfig, logger: Any = None) -> FakeClient:
        return self.clients[server.name]


class FakeToolError(Exception):
    """Stands in for vade_sdk.ToolError without importing the SDK."""

    def __init__(self, code: str, message: str = "rejected") -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class Applier:
    def __init__(self, *, fail_times: int = 0, code: str = "MANIFEST_INVALID") -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.fail_times = fail_times
        self.code = code

    async def __call__(self, bindings: Iterable[Any]) -> dict[str, Any]:
        snapshot = tuple(bindings)
        self.calls.append(snapshot)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise FakeToolError(self.code, "core rejected capabilities.update")
        return {"accepted": True, "cap_epoch": len(self.calls)}


def tool(name: str, description: str = "", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "description": description or f"tool {name}",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    payload.update(extra)
    return payload
