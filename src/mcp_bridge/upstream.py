"""Minimal MCP clients: newline-delimited JSON-RPC over stdio, JSON-RPC over HTTP.

No third-party MCP SDK is required. The bridge only needs four protocol verbs
(`initialize`, `notifications/initialized`, `tools/list`, `tools/call`) plus
`notifications/tools/list_changed` and `notifications/cancelled`; pulling in a
dependency for that would add a second protocol implementation to audit and a
mandatory install for every deployment.

Security posture:
  * credentials are read from environment variables at request time, never
    stored in config, never logged, and redacted from upstream error text;
  * an HTTP URL with embedded userinfo is rejected by the config parser;
  * upstream messages are bounded (stdio line limit, HTTP body cap) so a
    malicious server cannot exhaust memory before the 2 MB result cap applies.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any, Callable

from .config import ServerConfig
from .tools import (
    map_http_status,
    map_rpc_error,
    redact,
    sanitize_message,
)

__all__ = [
    "UpstreamFailure",
    "McpClient",
    "StdioClient",
    "HttpClient",
    "make_client",
    "list_all_tools",
    "MCP_PROTOCOL_VERSION",
    "CLIENT_INFO",
]

MCP_PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "vade-mcp-bridge", "version": "1.0.0"}
STDIO_LINE_LIMIT = 32 * 1024 * 1024
HTTP_BODY_LIMIT = 32 * 1024 * 1024
MAX_LIST_PAGES = 50


class UpstreamFailure(Exception):
    """A transport/protocol failure already mapped to a C-04 code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = sanitize_message(message)
        super().__init__(f"{code}: {self.message}")


class _RpcError(Exception):
    def __init__(self, code: Any, message: Any, data: Any = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(f"{code}: {message}")


def _initialize_params() -> dict[str, Any]:
    return {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": dict(CLIENT_INFO),
    }


class McpClient:
    """Common surface the manager depends on (also implemented by test fakes)."""

    server: ServerConfig

    def __init__(self, server: ServerConfig, logger: Any = None) -> None:
        self.server = server
        self.log = logger
        self.on_tools_changed: Callable[[], None] | None = None
        self.on_disconnect: Callable[[], None] | None = None
        self._next_id = 0
        self._secrets: tuple[str, ...] = ()

    # -- helpers shared by both transports
    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _resolve_secrets(self, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
        env = os.environ if env is None else env
        values: list[str] = []
        for name in list(self.server.headers_env.values()) + list(self.server.env_from.values()):
            value = env.get(name)
            if value:
                values.append(value)
        self._secrets = tuple(sorted(set(values), key=len, reverse=True))
        return self._secrets

    def _safe(self, text: Any) -> str:
        return redact(text, self._secrets)

    def _log(self, level: str, message: str, **fields: Any) -> None:
        if self.log is None:
            return
        cleaned = {key: (self._safe(value) if isinstance(value, str) else value) for key, value in fields.items()}
        cleaned["upstream"] = self.server.name
        getattr(self.log, level, self.log.info)(message, **cleaned)

    def _tools_changed(self) -> None:
        callback = self.on_tools_changed
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def _disconnected(self) -> None:
        callback = self.on_disconnect
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    # -- interface
    @property
    def connected(self) -> bool:  # pragma: no cover - overridden
        return False

    async def connect(self) -> dict[str, Any]:  # pragma: no cover - overridden
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def list_tools(self) -> list[dict[str, Any]]:  # pragma: no cover - overridden
        raise NotImplementedError

    async def call_tool(self, name: str, arguments: Mapping[str, Any], timeout: float | None = None) -> Any:
        raise NotImplementedError  # pragma: no cover

    async def _cancel(self, request_id: Any, reason: str) -> None:  # pragma: no cover
        return None


# ---------------------------------------------------------------------- stdio
class StdioClient(McpClient):
    def __init__(self, server: ServerConfig, logger: Any = None) -> None:
        super().__init__(server, logger)
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[Any] | None = None
        self._stderr: asyncio.Task[Any] | None = None
        self._pending: dict[Any, asyncio.Future[Any]] = {}
        self._write_lock = asyncio.Lock()
        self._background: set[asyncio.Task[Any]] = set()
        self._connected = False
        self._closing = False

    @property
    def connected(self) -> bool:
        return self._connected and self._proc is not None and self._proc.returncode is None

    async def connect(self) -> dict[str, Any]:
        if self.connected:
            return {}
        self._secrets = self._resolve_secrets()
        env = os.environ.copy()
        for child_name, env_name in self.server.env_from.items():
            value = os.environ.get(env_name)
            if value is None:
                self._log("warning", "upstream env var is unset", variable=env_name)
                continue
            env[child_name] = value

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.server.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.server.cwd,
                env=env,
                limit=STDIO_LINE_LIMIT,
            )
        except (OSError, ValueError) as exc:
            raise UpstreamFailure(
                "UNAVAILABLE",
                self._safe(f"{self.server.name}: cannot start stdio upstream: {type(exc).__name__}: {exc}"),
            ) from None

        self._closing = False
        self._reader = asyncio.create_task(self._read_loop(), name=f"mcp-stdio-reader-{self.server.name}")
        self._stderr = asyncio.create_task(self._drain_stderr(), name=f"mcp-stdio-stderr-{self.server.name}")

        try:
            result = await self._request("initialize", _initialize_params(), timeout=self.server.connect_timeout_s)
            await self._notify("notifications/initialized")
        except (asyncio.CancelledError, Exception):
            await self.close()
            raise
        self._connected = True
        self._log("info", "upstream connected", transport="stdio")
        return result if isinstance(result, Mapping) else {}

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        reason = "upstream closed stdout"
        try:
            while True:
                try:
                    line = await self._proc.stdout.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    reason = "upstream sent a message larger than the stdio line limit"
                    self._log("error", "upstream message too large")
                    break
                if not line:
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    message = json.loads(text.decode("utf-8", errors="replace"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._log("warning", "upstream wrote non-JSON to stdout")
                    continue
                for item in message if isinstance(message, list) else [message]:
                    self._dispatch(item)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            reason = f"stdio reader failed: {type(exc).__name__}"
            self._log("error", "stdio reader failed", error=reason)
        finally:
            was_connected = self._connected
            self._connected = False
            self._fail_pending("UNAVAILABLE", self._safe(f"{self.server.name}: {reason}"))
            if was_connected and not self._closing:
                self._log("warning", "upstream disconnected", reason=reason)
                self._disconnected()

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, Mapping):
            return
        has_id = "id" in message
        if has_id and ("result" in message or "error" in message):
            future = self._pending.pop(message.get("id"), None)
            if future is not None and not future.done():
                future.set_result(message)
            return
        if "method" not in message:
            return
        if has_id:
            # Server -> client request (sampling/roots/elicitation). The bridge
            # declares no client capabilities, so answering "method not found"
            # is both correct and necessary to keep the server from waiting.
            task = asyncio.ensure_future(
                self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {"code": -32601, "message": "client does not support this method"},
                    }
                )
            )
            self._background.add(task)
            task.add_done_callback(self._background.discard)
            return
        method = message.get("method")
        if method == "notifications/tools/list_changed":
            self._log("info", "upstream tools changed")
            self._tools_changed()
        elif method == "notifications/cancelled":
            return
        else:
            self._log("debug", "upstream notification", method=str(method))

    def _fail_pending(self, code: str, message: str) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(UpstreamFailure(code, message))
        self._pending.clear()

    async def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    return
                text = self._safe(line.decode("utf-8", errors="replace").strip())
                if text:
                    self._log("debug", "upstream stderr", line=text[:300])
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - stderr must never kill a call
            return

    async def _write(self, payload: Mapping[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            raise UpstreamFailure("UNAVAILABLE", self._safe(f"{self.server.name}: upstream is not running"))
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self._proc.stdin.write(encoded)
                await self._proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise UpstreamFailure(
                    "UNAVAILABLE", self._safe(f"{self.server.name}: write failed: {type(exc).__name__}")
                ) from None

    async def _request(self, method: str, params: Mapping[str, Any] | None, *, timeout: float) -> Any:
        request_id = self._id()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[request_id] = future
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = dict(params)
        try:
            await self._write(payload)
        except Exception:
            self._pending.pop(request_id, None)
            raise
        try:
            message = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            await self._cancel(request_id, "timeout")
            raise UpstreamFailure(
                "TIMEOUT", self._safe(f"{self.server.name}: {method} timed out after {timeout:.1f}s")
            ) from None
        except asyncio.CancelledError:
            self._pending.pop(request_id, None)
            await self._cancel(request_id, "cancelled")
            raise
        if "error" in message:
            error = message.get("error")
            error = error if isinstance(error, Mapping) else {}
            code, text = map_rpc_error(error.get("code"), error.get("message"), upstream=self.server.name)
            raise UpstreamFailure(code, self._safe(text))
        return message.get("result")

    async def _notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = dict(params)
        await self._write(payload)

    async def _cancel(self, request_id: Any, reason: str) -> None:
        """Best-effort `notifications/cancelled`; result is discarded either way."""
        try:
            await asyncio.wait_for(
                self._notify("notifications/cancelled", {"requestId": request_id, "reason": reason}),
                timeout=1.0,
            )
        except Exception:
            return

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_LIST_PAGES):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            result = await self._request("tools/list", params, timeout=self.server.call_timeout_s)
            result = result if isinstance(result, Mapping) else {}
            page = result.get("tools")
            if isinstance(page, list):
                tools.extend(item for item in page if isinstance(item, Mapping))
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                break
            cursor = next_cursor
        return tools

    async def call_tool(self, name: str, arguments: Mapping[str, Any], timeout: float | None = None) -> Any:
        return await self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
            timeout=timeout if timeout is not None else self.server.call_timeout_s,
        )

    async def close(self) -> None:
        self._closing = True
        self._connected = False
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
            except (OSError, RuntimeError):
                pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:  # pragma: no cover - unkillable process
                    pass
        # Join readers and pending protocol replies before the SDK closes its
        # loop. Keep stable references as completion callbacks mutate the set.
        tasks = [t for t in (self._reader, self._stderr, *self._background)
                 if t is not None and t is not asyncio.current_task()]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._background.clear()
        self._reader = None
        self._stderr = None
        self._fail_pending("UNAVAILABLE", self._safe(f"{self.server.name}: upstream closed"))


# ----------------------------------------------------------------------- http
class _HttpError(Exception):
    def __init__(self, status: int, message: str = "") -> None:
        self.status = status
        self.message = message
        super().__init__(message)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: following one would replay Authorization to a new URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 - stdlib hook
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class HttpClient(McpClient):
    def __init__(self, server: ServerConfig, logger: Any = None) -> None:
        super().__init__(server, logger)
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._connected = False
        self._init_lock = asyncio.Lock()
        self._warned_vars: set[str] = set()

    @property
    def connected(self) -> bool:
        return self._connected

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"vade-mcp-bridge/1.0 (+{self.server.name})",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        self._secrets = self._resolve_secrets()
        for header, env_name in self.server.headers_env.items():
            value = os.environ.get(env_name)
            if not value:
                if env_name not in self._warned_vars:
                    self._warned_vars.add(env_name)
                    self._log("warning", "upstream credential env var is unset", variable=env_name)
                continue
            if "\r" in value or "\n" in value:
                self._log("warning", "upstream credential contains CR/LF; refusing to send", variable=env_name)
                continue
            headers[header] = value
        return headers

    def _post_sync(self, payload: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, str], bytes]:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.server.url or "",
            data=body,
            headers=self._headers(),
            method="POST",
        )
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                status = int(getattr(response, "status", 200))
                headers = {key.lower(): value for key, value in response.headers.items()}
                data = response.read(HTTP_BODY_LIMIT + 1)
                if len(data) > HTTP_BODY_LIMIT:
                    raise _HttpError(413, "response body exceeds bridge limit")
                return status, headers, data
        except urllib.error.HTTPError as exc:
            try:
                exc.read(65536)
            except Exception:
                pass
            raise _HttpError(int(exc.code), "") from None
        except (socket.timeout, TimeoutError):
            raise _HttpError(408, "") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise _HttpError(408, "") from None
            raise _HttpError(0, type(exc.reason).__name__) from None
        except OSError as exc:
            raise _HttpError(0, type(exc).__name__) from None

    async def _post(self, payload: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, str], bytes]:
        try:
            status, headers, data = await asyncio.to_thread(self._post_sync, payload, timeout)
        except _HttpError as exc:
            if exc.status == 0:
                raise UpstreamFailure(
                    "UNAVAILABLE", self._safe(f"{self.server.name}: HTTP transport failed ({exc.message})")
                ) from None
            code, text = map_http_status(exc.status, upstream=self.server.name)
            raise UpstreamFailure(code, self._safe(text)) from None
        except asyncio.CancelledError:
            # The worker thread cannot be aborted; the caller discards the
            # result and the response is ignored when it eventually lands.
            raise
        session = headers.get("mcp-session-id")
        if session:
            self._session_id = session
        return status, headers, data

    def _decode(self, status: int, headers: Mapping[str, str], data: bytes) -> Any:
        if status in (202, 204) or not data:
            return None
        content_type = headers.get("content-type", "")
        try:
            if "text/event-stream" in content_type:
                messages = _parse_sse(data.decode("utf-8", errors="replace"))
                for message in messages:
                    if isinstance(message, Mapping) and "method" in message and "id" not in message:
                        self._handle_notification(message)
                for message in messages:
                    if isinstance(message, Mapping) and ("result" in message or "error" in message):
                        return message
                return None
            message = json.loads(data.decode("utf-8", errors="replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise UpstreamFailure("INTERNAL", self._safe(f"{self.server.name}: upstream returned invalid JSON")) from None
        if isinstance(message, list):
            for item in message:
                if isinstance(item, Mapping) and "method" in item and "id" not in item:
                    self._handle_notification(item)
            for item in message:
                if isinstance(item, Mapping) and ("result" in item or "error" in item):
                    return item
            return None
        if isinstance(message, Mapping) and "method" in message and "id" not in message:
            self._handle_notification(message)
            return None
        return message

    def _handle_notification(self, message: Mapping[str, Any]) -> None:
        if message.get("method") == "notifications/tools/list_changed":
            self._log("info", "upstream tools changed")
            self._tools_changed()
        else:
            self._log("debug", "upstream notification", method=str(message.get("method")))

    async def connect(self) -> dict[str, Any]:
        async with self._init_lock:
            if self._connected:
                return {}
            # A fresh POST session must not inherit a stale Mcp-Session-Id
            # from a connection that died.
            self._session_id = None
            self._protocol_version = None
            self._resolve_secrets()
            try:
                result = await self._request("initialize", _initialize_params(), timeout=self.server.connect_timeout_s)
                if not isinstance(result, Mapping):
                    raise UpstreamFailure(
                        "PROTOCOL_MISMATCH", self._safe(f"{self.server.name}: initialize returned no result")
                    )
                version = result.get("protocolVersion")
                self._protocol_version = str(version) if version else MCP_PROTOCOL_VERSION
                await self._notify("notifications/initialized")
            except Exception:
                self._connected = False
                raise
            self._connected = True
            self._log("info", "upstream connected", transport="http")
            return dict(result)

    async def _request(self, method: str, params: Mapping[str, Any] | None, *, timeout: float) -> Any:
        request_id = self._id()
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = dict(params)
        try:
            status, headers, data = await self._post(payload, timeout)
        except asyncio.CancelledError:
            # Best effort: the in-flight HTTP thread cannot be aborted, but the
            # server can be told to stop working on this request and the local
            # result is discarded with the cancelled task.
            try:
                await asyncio.shield(
                    asyncio.wait_for(
                        self._notify("notifications/cancelled", {"requestId": request_id, "reason": "cancelled"}),
                        timeout=0.5,
                    )
                )
            except Exception:
                pass
            raise
        message = self._decode(status, headers, data)
        if message is None:
            raise UpstreamFailure(
                "INTERNAL", self._safe(f"{self.server.name}: empty response to {method}")
            )
        if not isinstance(message, Mapping):
            raise UpstreamFailure("INTERNAL", self._safe(f"{self.server.name}: bad JSON-RPC response"))
        if message.get("id") is not None and str(message.get("id")) != str(request_id):
            # A notification raced the response; not fatal, but do not accept
            # another request's result as ours.
            raise UpstreamFailure("INTERNAL", self._safe(f"{self.server.name}: response id mismatch"))
        if "error" in message:
            error = message.get("error")
            error = error if isinstance(error, Mapping) else {}
            code, text = map_rpc_error(error.get("code"), error.get("message"), upstream=self.server.name)
            raise UpstreamFailure(code, self._safe(text))
        return message.get("result")

    async def _notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = dict(params)
        try:
            await self._post(payload, self.server.connect_timeout_s)
        except UpstreamFailure:
            # Notifications are best-effort: `notifications/cancelled` must not
            # turn a successful tool call into a failure.
            if method == "notifications/initialized":
                raise
            return

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_LIST_PAGES):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            result = await self._request("tools/list", params, timeout=self.server.call_timeout_s)
            result = result if isinstance(result, Mapping) else {}
            page = result.get("tools")
            if isinstance(page, list):
                tools.extend(item for item in page if isinstance(item, Mapping))
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                break
            cursor = next_cursor
        return tools

    async def call_tool(self, name: str, arguments: Mapping[str, Any], timeout: float | None = None) -> Any:
        return await self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
            timeout=timeout if timeout is not None else self.server.call_timeout_s,
        )

    async def close(self) -> None:
        # Stateless HTTP: dropping the session id is the whole shutdown. A
        # future DELETE /mcp session teardown can go here.
        self._connected = False
        self._session_id = None


def _parse_sse(text: str) -> list[Any]:
    messages: list[Any] = []
    data_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line.strip() == "":
            if data_lines:
                _push_sse(messages, "\n".join(data_lines))
                data_lines = []
    if data_lines:
        _push_sse(messages, "\n".join(data_lines))
    return messages


def _push_sse(messages: list[Any], payload: str) -> None:
    if payload.strip() in ("", "[DONE]"):
        return
    try:
        messages.append(json.loads(payload))
    except json.JSONDecodeError:
        return


def make_client(server: ServerConfig, logger: Any = None) -> McpClient:
    if server.transport == "stdio":
        return StdioClient(server, logger)
    if server.transport == "http":
        return HttpClient(server, logger)
    raise ValueError(f"unknown transport {server.transport!r}")


async def list_all_tools(client: McpClient) -> list[dict[str, Any]]:
    """`tools/list` with cursor pagination, bounded and tolerant of junk."""
    return await client.list_tools()
