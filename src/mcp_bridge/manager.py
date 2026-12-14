"""Discovery, change detection and capability publication.

One `BridgeManager` serves exactly one `ModuleApp` (one process). It owns the
upstream clients for the upstreams selected for this instance, turns their
`tools/list` into `ToolBinding`s, and asks the server layer to atomically
publish the full table. It is SDK-free so the update/rejection/retry rules can
be tested without a core and without a Vade transport.

Invariants (M5 §八):
  * always submit the FULL table, never a delta;
  * a rejected `capabilities.update` keeps the old table and is retried;
  * all upstreams offline => never publish an empty table;
  * the same table is not re-submitted every poll (no cap_epoch churn).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from .config import ServerConfig
from .tools import (
    MAX_WIRE_RESULT_BYTES,
    MAX_TOOL_NAME,
    NamePlan,
    clean_description,
    convert_call_result,
    plan_names,
    redact,
    resolve_idempotent,
    resolve_risk,
    sanitize_input_schema,
    sanitize_message,
)
from .upstream import McpClient, UpstreamFailure, make_client

__all__ = [
    "ToolBinding",
    "BuildOutcome",
    "CallFailure",
    "BridgeManager",
    "build_bindings",
]


class CallFailure(Exception):
    """A tool call failure already mapped to a C-04 code (no SDK dependency)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = sanitize_message(message)
        super().__init__(f"{code}: {self.message}")


@dataclass(frozen=True)
class ToolBinding:
    proxy_name: str
    server: str
    tool: str
    description: str
    risk: str
    idempotent: bool
    timeout_ms: int
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class BuildOutcome:
    bindings: tuple[ToolBinding, ...]
    skipped: tuple[Any, ...]  # tools.SkippedTool, kept loosely typed
    truncated: tuple[tuple[str, str], ...]
    warnings: tuple[str, ...]


def _timeout_for(server: ServerConfig, max_timeout_ms: int) -> int:
    value = min(int(server.timeout_ms), int(max_timeout_ms))
    return max(100, min(600_000, value))


def build_bindings(
    servers: Sequence[ServerConfig],
    tools_by_server: Mapping[str, Iterable[Mapping[str, Any]]],
    *,
    max_tools: int = 64,
    max_timeout_ms: int = 600_000,
) -> BuildOutcome:
    """Turn raw `tools/list` payloads into the Vade tool table.

    Deterministic order (upstream name, then tool name) is what makes the
    64-tool truncation auditable: the same config always drops the same tail.
    """
    by_name: dict[str, ServerConfig] = {server.name: server for server in servers}
    ordered_servers = sorted(by_name, key=lambda name: name)

    # Last duplicate wins is wrong (it hides a server bug); first wins and the
    # duplicate is skipped, matching "first tool with that name is the tool".
    tools: dict[str, dict[str, Mapping[str, Any]]] = {}
    duplicates: list[tuple[str, str]] = []
    for server_name in ordered_servers:
        collected: dict[str, Mapping[str, Any]] = {}
        for raw in tools_by_server.get(server_name, ()) or ():
            if not isinstance(raw, Mapping):
                continue
            name = raw.get("name")
            if not isinstance(name, str) or not name:
                continue
            if name in collected:
                duplicates.append((server_name, name))
                continue
            collected[name] = raw
        tools[server_name] = collected

    pairs = [(server, tool) for server in ordered_servers for tool in tools[server]]
    name_plan: NamePlan = plan_names(pairs, limit=max_tools)

    bindings: list[ToolBinding] = []
    warnings: list[str] = []
    for server_name, tool_name, proxy_name in name_plan.assigned:
        server = by_name[server_name]
        raw = tools[server_name][tool_name]
        annotations = raw.get("annotations")
        annotations = annotations if isinstance(annotations, Mapping) else None
        explicit = server.tool_risk.get(tool_name)
        risk = resolve_risk(explicit, annotations, server.risk_default)
        schema, schema_warnings = sanitize_input_schema(raw.get("inputSchema"))
        for warning in schema_warnings:
            warnings.append(f"{server_name}/{tool_name}: {warning}")
        bindings.append(
            ToolBinding(
                proxy_name=proxy_name,
                server=server_name,
                tool=tool_name,
                description=clean_description(raw.get("description"), server_name, tool_name),
                risk=risk,
                idempotent=resolve_idempotent(annotations),
                timeout_ms=_timeout_for(server, max_timeout_ms),
                input_schema=schema,
            )
        )
    for server_name, tool_name in duplicates:
        warnings.append(f"{server_name}/{tool_name}: duplicate tool name in tools/list; kept the first")
    for skipped in name_plan.skipped:
        warnings.append(f"{skipped.server}/{skipped.tool}: skipped ({skipped.reason})")
    if name_plan.truncated:
        warnings.append(
            f"{len(name_plan.truncated)} tool(s) dropped by the {max_tools}-tool per-instance limit "
            f"(sorted by upstream name): "
            + ", ".join(f"{server}/{tool}" for server, tool in name_plan.truncated[:8])
            + (" …" if len(name_plan.truncated) > 8 else "")
        )
    return BuildOutcome(tuple(bindings), tuple(name_plan.skipped), tuple(name_plan.truncated), tuple(warnings))


def _signature(bindings: Sequence[ToolBinding]) -> tuple[Any, ...]:
    return tuple(
        (
            binding.proxy_name,
            binding.server,
            binding.tool,
            binding.risk,
            binding.idempotent,
            binding.timeout_ms,
            binding.description,
            json.dumps(binding.input_schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
        for binding in bindings
    )


@dataclass
class _ServerState:
    name: str
    connected: bool = False
    tools: int = 0
    last_error: str | None = None
    last_seen: float | None = None
    health: str = "unknown"
    reason: str = "unobserved"


class BridgeManager:
    def __init__(
        self,
        servers: Sequence[ServerConfig],
        *,
        apply: Callable[[Sequence[ToolBinding]], Awaitable[Mapping[str, Any] | None]] | None = None,
        client_factory: Callable[[ServerConfig, Any], McpClient] = make_client,
        max_tools: int = 64,
        max_timeout_ms: int = 600_000,
        split_instance: bool | None = None,
        poll_interval_s: float = 300.0,
        retry_interval_s: float = 30.0,
        logger: Any = None,
        report_health: Callable[[str], Any] | None = None,
        table_capacity: Callable[[Sequence[ToolBinding]], int] | None = None,
    ) -> None:
        self._servers = tuple(servers)
        # A one-server aggregate is legal; production passes the resolved plan.
        self._split_instance = len(self._servers) == 1 and split_instance is not False
        self._by_server = {server.name: server for server in self._servers}
        self._apply = apply
        self._client_factory = client_factory
        self._max_tools = max_tools
        self._max_timeout_ms = max_timeout_ms
        self._poll_interval = max(0.01, float(poll_interval_s))
        self._retry_interval = max(0.01, float(retry_interval_s))
        self.log = logger

        self._clients: dict[str, McpClient] = {}
        self._tool_cache: dict[str, list[dict[str, Any]]] = {}
        self._states: dict[str, _ServerState] = {
            server.name: _ServerState(server.name) for server in self._servers
        }
        self._bindings: tuple[ToolBinding, ...] = ()
        self._by_proxy: dict[str, ToolBinding] = {}
        self._signature: tuple[Any, ...] | None = None
        self._pending_retry = False
        self._cap_epoch: int | None = None
        self._last_reason = "startup"
        self._running = False
        self._preflighting = False
        self._health_epoch = 0
        self._loop_task: asyncio.Task[Any] | None = None
        self._refresh_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._logged_warnings: set[str] = set()
        self._report_health = report_health
        self._table_capacity = table_capacity
        self._last_reported_health: str | None = None
        self._publish_health()

    # ------------------------------------------------------------- properties
    @property
    def servers(self) -> tuple[ServerConfig, ...]:
        return self._servers

    @property
    def bindings(self) -> tuple[ToolBinding, ...]:
        return self._bindings

    @property
    def running(self) -> bool:
        return self._running

    @property
    def cap_epoch(self) -> int | None:
        return self._cap_epoch

    def binding(self, proxy_name: str) -> ToolBinding | None:
        return self._by_proxy.get(proxy_name)

    # ------------------------------------------------------------------ utils
    def _secrets(self) -> tuple[str, ...]:
        values: list[str] = []
        for server in self._servers:
            for env_name in list(server.headers_env.values()) + list(server.env_from.values()):
                value = os.environ.get(env_name)
                if value:
                    values.append(value)
        return tuple(sorted(set(values), key=len, reverse=True))

    def _safe(self, text: Any) -> str:
        return redact(text, self._secrets())

    def _log(self, level: str, message: str, **fields: Any) -> None:
        if self.log is None:
            return
        cleaned = {key: (self._safe(value) if isinstance(value, str) else value) for key, value in fields.items()}
        try:
            getattr(self.log, level, self.log.info)(message, **cleaned)
        except Exception:  # a broken logger must not stop capability updates
            pass

    def _warn_once(self, message: str, **fields: Any) -> None:
        if message in self._logged_warnings:
            return
        self._logged_warnings.add(message)
        self._log("warning", message, **fields)

    # --------------------------------------------------------- service health
    def _publish_health(self) -> None:
        """Copy only the aggregate enum into the SDK's next normal heartbeat."""
        if self._preflighting or not callable(self._report_health):
            return
        try:
            health = self.status()["state"]
            if health != self._last_reported_health:
                self._report_health(health)
                self._last_reported_health = health
        except Exception:
            # Reporting must not change discovery, capabilities, or retries.
            # A callback's exception can contain local diagnostic information.
            self._warn_once("service health reporting unavailable")

    def _observe(self, state: _ServerState, health: str, reason: str) -> None:
        """Log transitions only. Neither cached tools nor errors prove liveness."""
        if self._preflighting:
            state.health, state.reason = "unknown", "preflight"
            return
        previous = state.health
        state.health, state.reason = health, reason
        if previous != health:
            self._log(
                "warning" if health in {"offline", "degraded"} else "info",
                "bridge upstream health changed",
                upstream=state.name,
                previous=previous,
                state=health,
                reason=reason,
            )

    def _lost(self, name: str) -> None:
        state = self._states[name]
        state.connected = False
        state.tools = 0
        state.last_error = None
        self._observe(state, "offline", "transport_closed")
        self._publish_health()

    def _watch(self, name: str, client: McpClient) -> None:
        def disconnected() -> None:
            # Late callbacks from a closed/replaced transport (including a
            # recycled client object) must not mark its successor offline.
            if self._clients.get(name) is not client or client.on_disconnect is not disconnected:
                return
            if not client.connected:
                self._lost(name)
            self._wake.set()

        client.on_disconnect = disconnected

    def _probe_failed(self, state: _ServerState, client: McpClient | None, code: str) -> None:
        # A failed probe over a still-open transport is not a disconnect.
        # Once loss is known, do not recover to degraded on a failed retry.
        if state.health == "offline":
            return
        if code == "UNAVAILABLE" and client is not None and not client.connected:
            self._observe(state, "offline", "unreachable")
        else:
            self._observe(state, "degraded", "probe_failed")

    # -------------------------------------------------------------- discovery
    async def _discover_one(self, server: ServerConfig) -> list[dict[str, Any]]:
        client = self._clients.get(server.name)
        if client is None or not client.connected:
            if client is not None:
                if self._states[server.name].connected:
                    self._lost(server.name)
                self._clients.pop(server.name, None)
                await client.close()
            client = self._client_factory(server, self.log)
            client.on_tools_changed = self._wake.set
            self._watch(server.name, client)
            self._clients[server.name] = client
            try:
                await asyncio.wait_for(client.connect(), timeout=server.connect_timeout_s)
            except asyncio.TimeoutError:
                raise UpstreamFailure(
                    "TIMEOUT", self._safe(f"{server.name}: initialize timed out after {server.connect_timeout_s:.1f}s")
                ) from None
        try:
            tools = await asyncio.wait_for(client.list_tools(), timeout=server.call_timeout_s)
        except asyncio.TimeoutError:
            raise UpstreamFailure(
                "TIMEOUT", self._safe(f"{server.name}: tools/list timed out after {server.call_timeout_s:.1f}s")
            ) from None
        if not isinstance(tools, list):
            raise UpstreamFailure("PROTOCOL_MISMATCH", self._safe(f"{server.name}: tools/list returned no array"))
        return [tool for tool in tools if isinstance(tool, Mapping)]

    async def _discover_all(self) -> dict[str, list[dict[str, Any]]]:
        epoch = self._health_epoch
        names = [server.name for server in self._servers]
        tasks = {name: asyncio.create_task(self._discover_one(self._by_server[name])) for name in names}
        try:
            return await self._collect(tasks, epoch)
        finally:
            # One cancelled probe must not leave its siblings starting children
            # after stop/preflight has already closed the transport table.
            for task in tasks.values():
                if not task.done() and not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    async def _collect(
        self, tasks: Mapping[str, asyncio.Task[Any]], epoch: int,
    ) -> dict[str, list[dict[str, Any]]]:
        results: dict[str, list[dict[str, Any]]] = {}
        for name, task in tasks.items():
            try:
                tools = await task
                if epoch != self._health_epoch:
                    continue
            except UpstreamFailure as exc:
                if epoch != self._health_epoch:
                    continue
                state = self._states[name]
                state.connected = False
                state.tools = 0
                state.last_error = sanitize_message(self._safe(exc.message))
                client = self._clients.pop(name, None)
                self._probe_failed(state, client, exc.code)
                if client is not None:
                    await self._quiet_close(client)
                self._log(
                    "warning",
                    "upstream unavailable",
                    upstream=name,
                    code=exc.code,
                    error=state.last_error,
                )
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # defensive: one bad client must not stop the others
                if epoch != self._health_epoch:
                    continue
                state = self._states[name]
                state.connected = False
                state.tools = 0
                state.last_error = sanitize_message(f"{type(exc).__name__}")
                client = self._clients.pop(name, None)
                self._probe_failed(state, client, "INTERNAL")
                if client is not None:
                    await self._quiet_close(client)
                self._log("warning", "upstream unavailable", upstream=name, error=state.last_error)
                continue
            # A last reply and EOF can arrive in the same event-loop tick.
            # Never report an old reply as proof of a recovered connection.
            client = self._clients.get(name)
            if client is None:
                continue  # intentional stop while discovery was pending
            if not client.connected:
                self._lost(name)
                continue
            state = self._states[name]
            state.connected = True
            self._observe(state, "ok", "discovered")
            state.tools = len(tools)
            state.last_error = None
            state.last_seen = time.time()
            self._tool_cache[name] = tools
            results[name] = tools
        # Publish once per observation cycle, not one intermediate aggregate
        # for each success/failure as concurrent discoveries finish.
        self._publish_health()
        return results

    # --------------------------------------------------------------- publish
    def _prepare(self, tools_by_server: Mapping[str, list[dict[str, Any]]]) -> BuildOutcome:
        outcome = build_bindings(
            self._servers, tools_by_server, max_tools=self._max_tools,
            max_timeout_ms=self._max_timeout_ms,
        )
        if not self._table_capacity or not outcome.bindings:
            return outcome
        count = self._table_capacity(outcome.bindings)
        if not 0 < count <= len(outcome.bindings):
            raise ValueError("no valid capability table fits a single frame")
        if count == len(outcome.bindings):
            return outcome
        # Keep the manager, the SDK table and the Core manifest identical.
        # Never replace a real upstream schema with a permissive one for space.
        dropped = tuple((item.server, item.tool) for item in outcome.bindings[count:])
        warning = f"{len(dropped)} tool(s) dropped by the single-frame capability budget (sorted tail)"
        return BuildOutcome(outcome.bindings[:count], outcome.skipped, dropped + outcome.truncated,
                            (*outcome.warnings, warning))

    async def preflight(self) -> BuildOutcome:
        """Discover once and hold the table locally, before registration.

        Used by `main()` so the very first `module/register` already carries
        the upstream tools instead of registering empty and immediately
        updating. Clients are closed afterwards; the serving loop reconnects.
        """
        self._preflighting = True
        try:
            tools_by_server = await self._discover_all()
            outcome = self._prepare(tools_by_server)
            self._remember(outcome)
        finally:
            self._preflighting = False
            await self._close_clients()
        self._log(
            "info",
            "preflight discovery complete",
            tools=len(outcome.bindings),
            upstreams=len(tools_by_server),
        )
        for warning in outcome.warnings:
            self._warn_once(warning)
        return outcome

    async def refresh(self, reason: str = "poll") -> bool:
        """Discover all upstreams and publish the full table if it changed.

        Returns True only when `apply` accepted a new table.
        """
        async with self._refresh_lock:
            self._last_reason = reason
            tools_by_server = await self._discover_all()
            connected = [name for name, state in self._states.items() if state.connected]
            # A temporarily offline upstream must not make its tools vanish
            # from the model's table: reuse the last successful tools/list for
            # this upstream. Calls to them answer UNAVAILABLE until it is back.
            effective = dict(tools_by_server)
            for server in self._servers:
                if server.name not in effective and server.name in self._tool_cache:
                    effective[server.name] = self._tool_cache[server.name]
                    self._log(
                        "debug",
                        "using cached tools for offline upstream",
                        upstream=server.name,
                        tools=len(self._tool_cache[server.name]),
                    )
            outcome = self._prepare(effective)
            for warning in outcome.warnings:
                self._warn_once(warning)

            if not connected:
                if self._bindings:
                    self._log(
                        "warning",
                        "all upstreams offline; keeping the old tool table",
                        tools=len(self._bindings),
                        reason=reason,
                    )
                return False
            if not outcome.bindings and self._bindings:
                # A reachable-but-empty upstream is more likely a broken
                # upstream than an intentional "remove every tool"; never make
                # the model lose all tools on a transient empty list.
                self._log(
                    "warning",
                    "upstreams returned no tools; refusing to publish an empty table",
                    tools=len(self._bindings),
                    reason=reason,
                )
                return False

            signature = _signature(outcome.bindings)
            if signature == self._signature and not self._pending_retry:
                return False
            if self._apply is None:
                self._remember(outcome)
                return True
            try:
                result = await self._apply(outcome.bindings)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._pending_retry = True
                code = getattr(exc, "code", "MANIFEST_INVALID")
                self._log(
                    "error",
                    "capabilities.update rejected; keeping the old tool table",
                    code=code,
                    error=sanitize_message(self._safe(str(exc))),
                    reason=reason,
                )
                return False
            if isinstance(result, Mapping) and result.get("accepted") is False:
                self._pending_retry = True
                self._log(
                    "error",
                    "capabilities.update rejected; keeping the old tool table",
                    code="MANIFEST_INVALID",
                    reason=reason,
                )
                return False

            old_names = {binding.proxy_name for binding in self._bindings}
            new_names = {binding.proxy_name for binding in outcome.bindings}
            added = sorted(new_names - old_names)
            removed = sorted(old_names - new_names)
            self._remember(outcome)
            self._pending_retry = False
            if isinstance(result, Mapping) and isinstance(result.get("cap_epoch"), int):
                self._cap_epoch = result["cap_epoch"]
            self._log(
                "info",
                "capabilities updated",
                reason=reason,
                cap_epoch=self._cap_epoch,
                tools=len(self._bindings),
                added=len(added),
                removed=len(removed),
            )
            return True

    def _remember(self, outcome: BuildOutcome) -> None:
        self._bindings = outcome.bindings
        self._by_proxy = {binding.proxy_name: binding for binding in outcome.bindings}
        self._signature = _signature(outcome.bindings)

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._loop(), name="mcp-bridge-updates")
        try:
            await self.refresh("startup")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # registration must survive a bad first refresh
            self._log("error", "startup refresh failed", error=sanitize_message(f"{type(exc).__name__}"))

    async def stop(self) -> None:
        self._running = False
        self._wake.set()
        task = self._loop_task
        self._loop_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_clients()

    async def _close_clients(self) -> None:
        clients = list(self._clients.values())
        self._clients.clear()
        self._health_epoch += 1
        for state in self._states.values():
            state.connected = False
            state.tools = 0
            state.last_error = None
            self._observe(state, "unknown", "intentional_close")
        self._publish_health()
        for client in clients:
            try:
                await client.close()
            except Exception:
                pass

    def _needs_retry(self) -> bool:
        if self._pending_retry:
            return True
        return any(not state.connected for state in self._states.values())

    async def _loop(self) -> None:
        try:
            await self._poll()
        finally:
            # The SDK owns the event loop and may cancel remaining tasks on
            # exit without calling stop(). Only the active generation owns
            # these clients. Explicit stop() detaches this task and cleans up.
            if self._loop_task is asyncio.current_task():
                self._running = False
                self._loop_task = None
                await self._close_clients()

    async def _poll(self) -> None:
        while self._running:
            delay = self._retry_interval if self._needs_retry() else self._poll_interval
            woken = False
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
                woken = True
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break
            self._wake.clear()
            if not self._running:
                break
            try:
                await self.refresh("list_changed" if woken else "poll")
            except asyncio.CancelledError:
                break
            except Exception as exc:  # the loop must survive a bad refresh
                self._log("error", "refresh failed", error=sanitize_message(f"{type(exc).__name__}"))

    # ------------------------------------------------------------------- calls
    def _server_for(self, binding: ToolBinding) -> ServerConfig:
        server = self._by_server.get(binding.server)
        if server is None:
            raise CallFailure("NOT_FOUND", f"upstream {binding.server!r} is not configured in this instance")
        return server

    async def invoke(self, binding: ToolBinding, arguments: Mapping[str, Any]) -> dict[str, Any]:
        server = self._server_for(binding)
        timeout_s = min(binding.timeout_ms, server.timeout_ms) / 1000.0
        started = time.monotonic()
        client = self._clients.get(binding.server) if self._running else None
        ephemeral = False
        if client is None or not client.connected:
            if self._running:
                self._log(
                    "warning",
                    "tool call rejected: upstream is not connected",
                    upstream=binding.server,
                    tool=binding.tool,
                    code="UNAVAILABLE",
                )
                raise CallFailure("UNAVAILABLE", f"upstream {binding.server!r} is not connected")
            client = self._client_factory(server, self.log)
            ephemeral = True
            try:
                await asyncio.wait_for(client.connect(), timeout=server.connect_timeout_s)
            except asyncio.TimeoutError:
                await self._quiet_close(client)
                raise CallFailure("TIMEOUT", f"upstream {binding.server!r} initialize timed out") from None
            except UpstreamFailure as exc:
                await self._quiet_close(client)
                raise CallFailure(exc.code, self._safe(exc.message)) from None
            except Exception as exc:
                await self._quiet_close(client)
                raise CallFailure("UNAVAILABLE", f"upstream {binding.server!r} is unavailable: {type(exc).__name__}") from None
        try:
            raw = await asyncio.wait_for(
                client.call_tool(binding.tool, dict(arguments), timeout=timeout_s),
                timeout=timeout_s + 0.5,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self._log(
                "warning",
                "upstream call timed out",
                upstream=binding.server,
                tool=binding.tool,
                duration_ms=int((time.monotonic() - started) * 1000),
                code="TIMEOUT",
            )
            raise CallFailure("TIMEOUT", f"upstream {binding.server!r} call timed out") from None
        except UpstreamFailure as exc:
            self._log(
                "warning",
                "upstream call failed",
                upstream=binding.server,
                tool=binding.tool,
                duration_ms=int((time.monotonic() - started) * 1000),
                code=exc.code,
            )
            raise CallFailure(exc.code, self._safe(exc.message)) from None
        except Exception as exc:
            self._log(
                "error",
                "upstream call failed",
                upstream=binding.server,
                tool=binding.tool,
                duration_ms=int((time.monotonic() - started) * 1000),
                code="INTERNAL",
            )
            raise CallFailure("INTERNAL", f"upstream {binding.server!r} failed: {type(exc).__name__}") from None
        finally:
            if ephemeral:
                await self._quiet_close(client)
        result = convert_call_result(raw, MAX_WIRE_RESULT_BYTES)
        self._log(
            "info",
            "upstream call ok",
            upstream=binding.server,
            tool=binding.tool,
            duration_ms=int((time.monotonic() - started) * 1000),
            truncated=bool(result.get("truncated")),
        )
        return result

    async def _quiet_close(self, client: McpClient) -> None:
        try:
            await client.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        """Local view. A cached binding count is not an upstream heartbeat."""
        upstreams = {}
        for name, item in self._states.items():
            client = self._clients.get(name)
            # Process exit may be visible before the EOF callback is scheduled.
            # Reading status never starts a probe, changes state or wakes a retry.
            lost = item.connected and client is not None and not client.connected
            upstreams[name] = {
                "connected": item.connected and not lost,
                "health": "offline" if lost else item.health,
                "reason": "transport_closed" if lost else item.reason,
                "tools": 0 if lost else item.tools,
                "error": None if lost else item.last_error,
            }
        if self._split_instance:
            state = upstreams[self._servers[0].name]["health"]
        elif not upstreams or all(row["health"] == "unknown" for row in upstreams.values()):
            state = "unknown"
        elif not any(row["connected"] for row in upstreams.values()):
            state = "degraded" if self._bindings else "offline"
        elif any(self._by_server[name].critical and not row["connected"] for name, row in upstreams.items()):
            state = "degraded"
        else:
            state = "ok"
        return {
            "state": state,
            "tools": len(self._bindings),
            "cap_epoch": self._cap_epoch,
            "pending_retry": self._pending_retry,
            "upstreams": upstreams,
        }
