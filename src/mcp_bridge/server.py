"""Vade adapter: ModuleApp + ToolSpec + one BridgeManager per process.

Startup order matters. `main()` discovers upstream tools *before* `app.run()`
so `module/register` already carries the real table; later changes go through
`app.replace_tools()` (`module/capabilities.update`). If every upstream is down
the module still registers, with zero tools, and the manager retries every
`bridge.retry_interval_s`.

The SDK's `ToolSpec.input_schema` is derived from the function signature and is
not settable in 0.1, but an MCP upstream owns an arbitrary JSON Schema. We build
the spec with a placeholder signature, then set `fn` and `input_schema` with
`object.__setattr__`. That is the one deliberate escape hatch in this module:
rebuilding the schema from Python annotations would silently drop enums,
nested objects and descriptions, i.e. the model would get the wrong argument
contract. Everything else (name, description, risk, timeout, idempotent) goes
through the normal `ToolSpec` constructor and its validation.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any, Mapping, Sequence

from .config import (
    BridgeConfig,
    ConfigError,
    InstancePlan,
    load_config,
    resolve_instance,
)
from .diagnostics import HealthStateReader, health_page
from .manager import BridgeManager, CallFailure, ToolBinding

__all__ = [
    "MODULE_ID",
    "MODULE_VERSION",
    "build_app",
    "make_tool_spec",
    "apply_bindings",
    "high_risk_notice",
    "main",
]

MODULE_ID = "com.example.mcp-bridge"
MODULE_VERSION = "1.0.0"


def _placeholder() -> None:
    """Stand-in signature for `ToolSpec`; replaced by the proxy below."""
    return None


def _make_sdk_app_class() -> type:
    from vade_sdk import ModuleApp

    class BridgeApp(ModuleApp):
        """Zero-tool registration is a valid state for this one module.

        The SDK's generic `check()` flags an empty `capabilities.tools`, which
        is the right default for a static module. mcp-bridge's table comes from
        an external dependency (M5 §四: "启动时若无上游，可为零工具版本"), and
        core's registry accepts zero tools, so `--check` must not fail a
        correctly configured bridge that simply has no upstream reachable.
        """

        def _manifest_with(self, tools: Mapping[str, Any]) -> dict[str, Any]:
            # Both registration and replace_tools use this SDK 0.2 builder.
            # Optional UI must not make a formerly valid tool table exceed
            # C-01. Reserve room for the longer update RPC and request id.
            payload = super()._manifest_with(tools)
            if "ui" in payload:
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if len(body) + 256 > self.max_payload:
                    payload.pop("ui")
            return payload

        def check(self) -> list[str]:
            problems = super().check()
            return [p for p in problems if not p.startswith("capabilities.tools is empty")]

    return BridgeApp


def make_tool_spec(binding: ToolBinding, manager: BridgeManager) -> Any:
    """One `ToolSpec` whose dispatch goes to `manager.invoke(binding, ...)`."""
    from vade_sdk import ToolError, ToolSpec

    async def invoke(**kwargs: Any) -> Any:
        try:
            return await manager.invoke(binding, kwargs)
        except CallFailure as exc:
            raise ToolError(exc.code, exc.message) from None

    spec = ToolSpec(
        name=binding.proxy_name,
        fn=_placeholder,
        description=binding.description,
        risk=binding.risk,
        timeout_ms=binding.timeout_ms,
        idempotent=binding.idempotent,
    )
    # See the module docstring: the upstream schema is the contract.
    object.__setattr__(spec, "fn", invoke)
    object.__setattr__(spec, "input_schema", dict(binding.input_schema))
    return spec


async def apply_bindings(app: Any, manager: BridgeManager, bindings: Sequence[ToolBinding]) -> Mapping[str, Any]:
    """Publish a full table through `replace_tools` (atomic on core's answer)."""
    specs = [make_tool_spec(binding, manager) for binding in bindings]
    return await app.replace_tools(specs)


class _RegistrationHook:
    """Wrap any SDK logger and fire a callback after `registered`.

    `serve()` has no `on_ready` callback and the module CLI is frozen, so the
    "registered" log line is the only in-loop signal available. The callback
    creates the manager task; it runs after `serve()` sets `app._transport`, so
    the first `replace_tools` reaches core instead of swapping only the local
    table. Wrapping (rather than subclassing `vade_sdk.logging.JsonLogger`)
    keeps the adapter on the SDK's four public names.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.on_registered: Any = None

    @property
    def instance_id(self) -> str:
        return self._inner.instance_id

    @instance_id.setter
    def instance_id(self, value: str) -> None:
        self._inner.instance_id = value

    def emit(self, level: str, message: str, **fields: Any) -> None:
        self._inner.emit(level, message, **fields)
        if message == "registered" and self.on_registered is not None:
            try:
                self.on_registered()
            except Exception:
                pass

    def debug(self, message: str, **fields: Any) -> None:
        self.emit("debug", message, **fields)

    def info(self, message: str, **fields: Any) -> None:
        self.emit("info", message, **fields)

    def warning(self, message: str, **fields: Any) -> None:
        self.emit("warning", message, **fields)

    def error(self, message: str, **fields: Any) -> None:
        self.emit("error", message, **fields)


def _instance(*, instance_id: str, pages: list[dict[str, Any]], logger: Any = None) -> Any:
    return _make_sdk_app_class()(
        module_id=MODULE_ID,
        version=MODULE_VERSION,
        concurrency="pooled",
        display_name="MCP 桥接",
        priority=0,
        capabilities=["tools"],
        instance_id=instance_id,
        max_concurrency=8,
        ui_pages=pages,
        logger=logger,
    )


def _setup_only_app() -> Any:
    # D112: authenticated SDK pairing only. Do not construct BridgeManager,
    # discover tools, read TOML, or derive any upstream from the environment.
    lines = (
        "此实例仅用于验证接入。未配置上游，工具数为 0。",
        "要使用工具，请由运维按模块说明独立部署 MCP 桥接，为每个上游单独配置并登记。",
        "请勿在会话中发送密钥。完成验证后，可在管理页停用或撤销这个验证实例。",
    )
    page = {
        "id": "bridge_setup",
        "title": "接入说明（无上游）",
        "version": 1,
        "schema": {
            "type": "column",
            "props": {"gap": "m"},
            "children": [{"type": "text", "props": {"text": line}} for line in lines],
        },
    }
    return _instance(instance_id="main", pages=[page])


def build_app(
    config: BridgeConfig,
    plan: InstancePlan,
    *,
    logger: Any = None,
) -> tuple[Any, BridgeManager]:
    """Build the app and manager for this instance (no upstream I/O yet)."""
    show_health = config.health_page is True and bool(plan.servers)
    app = _instance(
        instance_id=plan.instance_id,
        pages=[health_page()] if show_health else [],
        logger=logger,
    )
    hook = _RegistrationHook(app.log)
    app.log = hook

    manager: BridgeManager

    async def _apply(bindings: Sequence[ToolBinding]) -> Mapping[str, Any]:
        return await apply_bindings(app, manager, bindings)

    def _table_capacity(bindings: Sequence[ToolBinding]) -> int:
        # The 64-tool count and per-schema cap do not bound their combined
        # JSON size. Measure the actual SDK projection including UI fallback;
        # reserve room for the longer capabilities.update request envelope.
        specs = [(b.proxy_name, make_tool_spec(b, manager)) for b in bindings]

        def fits(n: int) -> bool:
            manifest = app._manifest_with(dict(specs[:n]))
            body = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return len(body) + 256 <= app.max_payload

        if fits(len(specs)):
            return len(specs)
        low, high = 0, len(specs) - 1
        while low < high:
            mid = (low + high + 1) // 2
            if fits(mid):
                low = mid
            else:
                high = mid - 1
        return low

    manager = BridgeManager(
        plan.servers,
        table_capacity=_table_capacity,
        apply=_apply,
        split_instance=plan.mode == "split",
        max_tools=config.max_tools,
        max_timeout_ms=config.max_timeout_ms,
        poll_interval_s=config.poll_interval_s,
        retry_interval_s=config.retry_interval_s,
        logger=hook,
        # Older SDKs have no heartbeat extension; never simulate a disconnect.
        report_health=getattr(app, "set_service_health", None) if plan.servers else None,
    )

    if show_health:
        app.on_rpc("state/get", HealthStateReader(manager))

    def _on_registered() -> None:
        loop = asyncio.get_running_loop()
        loop.create_task(manager.start())

    hook.on_registered = _on_registered
    return app, manager


def _arg_value(argv: Sequence[str], flag: str) -> str | None:
    value: str | None = None
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            value = argv[index + 1]
        elif item.startswith(flag + "="):
            value = item.split("=", 1)[1]
    return value


def high_risk_notice(app: Any, argv: Sequence[str]) -> str | None:
    """Standalone has no approval gate; make a high-risk tool say so."""
    name = _arg_value(argv, "--standalone")
    if not name:
        return None
    spec = app.tool(name)
    if spec is None or spec.risk != "high":
        return None
    return (
        f"WARNING: tool {name} has risk=high; --standalone runs it without an approval gate. "
        "Under core the same call requires approval."
    )


def _offline_app() -> tuple[Any, BridgeManager]:
    config = BridgeConfig(servers=())
    plan = InstancePlan(instance_id="main", servers=(), mode="split", selector="all")
    return build_app(config, plan)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    offline = any(
        item in ("--print-manifest", "--check", "--health", "--help", "-h", "--version")
        or item.startswith("--help=")
        for item in args
    )

    if offline:
        try:
            app, _ = _offline_app()
        except Exception as exc:  # SDK missing / broken install
            sys.stderr.write(f"cannot build module: {type(exc).__name__}: {exc}\n")
            return 2
        return app.run(args)

    try:
        config = load_config(required=True)
        assert config is not None
        plan = resolve_instance(config)
        app, manager = build_app(config, plan)
    except ConfigError as exc:
        sys.stderr.write(f"config: {exc}\n")
        return 2
    except Exception as exc:
        sys.stderr.write(f"cannot build module: {type(exc).__name__}: {exc}\n")
        return 2

    try:
        asyncio.run(manager.preflight())
    except Exception as exc:  # discovery must never prevent registration
        app.log.warning("preflight discovery failed", code="UNAVAILABLE", error=type(exc).__name__)

    for binding in manager.bindings:
        try:
            app.add_tool(make_tool_spec(binding, manager))
        except Exception as exc:
            app.log.error("cannot register discovered tool", code="MANIFEST_INVALID", error=str(exc))

    notice = high_risk_notice(app, args)
    if notice:
        sys.stderr.write(notice + "\n")

    app.log.info(
        "bridge configured",
        upstreams=",".join(plan.names) or "-",
        instance_mode=plan.mode,
        tools=len(app.tool_names),
    )
    return app.run(args)
