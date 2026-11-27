#!/usr/bin/env python3
"""A deliberately small MCP server used by the bridge tests.

Two transports, one tool table:

    python tests/fake_mcp_server.py --stdio
    python tests/fake_mcp_server.py --http 8765 [--require-header X-Api-Key]

Tools:
  echo            text result
  delete-all      NO annotations (the bridge must treat it as high risk)
  safe_read       annotations.readOnlyHint = true (low risk if trusted)
  picture         image content with ~400 KB base64 (must never be inlined)
  read_notes      embedded resource (body must never be inlined)
  slow            sleeps; used for timeout/cancel
  trigger_change  adds `extra`, then emits notifications/tools/list_changed

`--collision-tools` adds `same-tool` and `same.tool`, which both mangle to
`s_fake_same_tool`; `--many-tools N` adds N synthetic tools.

stdout is protocol-only; diagnostics go to stderr. The fake never prints the
Authorization header it receives.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

SERVER_NAME = "fake"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2025-06-18"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"p" * 300_000


def tool_list(collision: bool = False, many: int = 0, extra: bool = False) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "echo",
            "description": "Echo the given text back.",
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "text to echo"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "delete-all",
            "description": "Delete every record. Has no annotations and no risk hint.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "safe_read",
            "description": "Read-only inspection; annotated readOnlyHint.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "idempotentHint": True},
        },
        {
            "name": "picture",
            "description": "Return a PNG image.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "read_notes",
            "description": "Return notes as an embedded resource.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "slow",
            "description": "Sleep for the given number of seconds.",
            "inputSchema": {
                "type": "object",
                "properties": {"seconds": {"type": "number"}},
                "required": ["seconds"],
                "additionalProperties": False,
            },
        },
        {
            "name": "trigger_change",
            "description": "Add the `extra` tool and emit tools/list_changed.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    ]
    if collision:
        for name in ("same-tool", "same.tool"):
            tools.append(
                {
                    "name": name,
                    "description": f"Collision probe {name}",
                    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                }
            )
    if extra:
        tools.append(
            {
                "name": "extra",
                "description": "Tool added at runtime.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            }
        )
    for index in range(many):
        tools.append(
            {
                "name": f"tool{index:03d}",
                "description": f"Synthetic tool {index}",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            }
        )
    return tools


class FakeMcp:
    def __init__(self, *, collision: bool = False, many: int = 0, page_size: int = 0) -> None:
        self.collision = collision
        self.many = many
        self.page_size = page_size
        self.extra = False
        self.lock = threading.Lock()

    def tools(self) -> list[dict[str, Any]]:
        with self.lock:
            return tool_list(self.collision, self.many, self.extra)

    def tool_page(self, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        tools = self.tools()
        if self.page_size <= 0:
            return tools, None
        start = 0
        if cursor:
            try:
                start = max(0, int(cursor))
            except ValueError:
                start = 0
        end = start + self.page_size
        return tools[start:end], (str(end) if end < len(tools) else None)

    def invoke(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "echo":
            return {"content": [{"type": "text", "text": f"echo: {arguments.get('text', '')}"}], "isError": False}
        if name == "delete-all":
            return {"content": [{"type": "text", "text": "deleted everything"}], "isError": False}
        if name == "safe_read":
            return {"content": [{"type": "text", "text": "safe read"}], "isError": False}
        if name == "picture":
            encoded = base64.b64encode(PNG_BYTES).decode("ascii")
            return {
                "content": [
                    {"type": "text", "text": "image follows"},
                    {"type": "image", "mimeType": "image/png", "data": encoded},
                ],
                "isError": False,
            }
        if name == "read_notes":
            return {
                "content": [
                    {
                        "type": "resource",
                        "resource": {
                            "uri": "file:///notes.txt",
                            "mimeType": "text/plain",
                            "text": "TOP-SECRET-RESOURCE-BODY",
                        },
                    }
                ],
                "isError": False,
            }
        if name == "slow":
            time.sleep(float(arguments.get("seconds", 1)))
            return {"content": [{"type": "text", "text": "slept"}], "isError": False}
        if name == "trigger_change":
            with self.lock:
                self.extra = True
            return {"content": [{"type": "text", "text": "changed"}], "isError": False}
        if name == "extra":
            return {"content": [{"type": "text", "text": "extra tool"}], "isError": False}
        return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}


def rpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_message(fake: FakeMcp, message: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    """Return (response, tools_changed). Notifications get no response."""
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        result = {
            "protocolVersion": message.get("params", {}).get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
        return rpc_result(request_id, result), False
    if method == "notifications/initialized":
        return None, False
    if method == "tools/list":
        params = message.get("params") or {}
        page, next_cursor = fake.tool_page(params.get("cursor"))
        result: dict[str, Any] = {"tools": page}
        if next_cursor:
            result["nextCursor"] = next_cursor
        return rpc_result(request_id, result), False
    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return rpc_error(request_id, -32602, "arguments must be an object"), False
        before = len(fake.tools())
        result = fake.invoke(str(name), arguments)
        after = len(fake.tools())
        changed = method == "tools/call" and str(name) == "trigger_change" and after > before
        return rpc_result(request_id, result), changed
    if method == "notifications/cancelled":
        return None, False
    if request_id is None:
        return None, False
    return rpc_error(request_id, -32601, f"method not found: {method}"), False


async def run_stdio(fake: FakeMcp) -> int:
    loop = asyncio.get_running_loop()
    write_lock = asyncio.Lock()
    reader = asyncio.StreamReader(limit=32 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)

    async def send(payload: dict[str, Any]) -> None:
        async with write_lock:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()

    async def dispatch(message: dict[str, Any]) -> None:
        response, changed = handle_message(fake, message)
        if response is not None:
            await send(response)
        if changed:
            await send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    tasks: set[asyncio.Task[Any]] = set()
    while True:
        line = await reader.readline()
        if not line:
            break
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            await send(rpc_error(None, -32700, "parse error"))
            continue
        if isinstance(message, list):  # JSON-RPC batch is not exercised by the bridge
            for item in message:
                if isinstance(item, dict):
                    task = asyncio.create_task(dispatch(item))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
            continue
        if not isinstance(message, dict):
            continue
        task = asyncio.create_task(dispatch(message))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    for task in list(tasks):
        task.cancel()
    return 0


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeMcp/0.1"
    fake: FakeMcp
    require_header: str | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003 - stdlib signature
        sys.stderr.write("fake-http: " + (format % args) + "\n")

    def _authorized(self) -> bool:
        if not self.require_header:
            return True
        expected = os.environ.get("MCP_FAKE_TOKEN", "test-token")
        return self.headers.get(self.require_header) == expected

    def _send(self, status: int, payload: dict[str, Any] | None, *, session: bool = True) -> None:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        if session:
            self.send_header("Mcp-Session-Id", "fake-session-1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - stdlib signature
        if self.path.rstrip("/") == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/mcp")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.rstrip("/") not in ("/mcp", ""):
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > 8 * 1024 * 1024:
            self._send(413, {"error": "too large"})
            return
        raw = self.rfile.read(length)
        try:
            message = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            self._send(400, rpc_error(None, -32700, "parse error"))
            return
        if not isinstance(message, dict):
            self._send(400, rpc_error(None, -32600, "invalid request"))
            return
        response, changed = handle_message(self.fake, message)
        if response is None:
            self._send(202, None)
            return
        # Server-initiated notifications cannot be pushed over a plain POST;
        # the bridge's poll covers them. `changed` is deliberately unused here.
        self._send(200, response)

    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        # The bridge does not open the optional SSE stream; say so explicitly
        # instead of hanging, so a client can fall back to polling.
        self._send(405, {"error": "GET SSE stream not supported by fake"})

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib signature
        self._send(204, None)


def run_http(fake: FakeMcp, port: int, require_header: str | None) -> int:
    handler = type(
        "BoundHandler",
        (_Handler,),
        {"fake": fake, "require_header": require_header},
    )
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    sys.stderr.write(f"fake-http listening on 127.0.0.1:{server.server_address[1]}\n")
    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fake MCP server for mcp-bridge tests")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stdio", action="store_true")
    mode.add_argument("--http", type=int, metavar="PORT")
    parser.add_argument("--require-header", metavar="NAME")
    parser.add_argument("--collision-tools", action="store_true")
    parser.add_argument("--many-tools", type=int, default=0)
    parser.add_argument("--page-size", type=int, default=0)
    args = parser.parse_args(argv)

    fake = FakeMcp(collision=args.collision_tools, many=args.many_tools, page_size=args.page_size)
    if args.stdio:
        return asyncio.run(run_stdio(fake))
    return run_http(fake, args.http, args.require_header)


if __name__ == "__main__":
    raise SystemExit(main())
