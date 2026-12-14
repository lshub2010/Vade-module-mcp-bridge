"""Adapter tests: ModuleApp wiring, manifest hygiene, replace_tools semantics.

Skipped when vade-sdk is not installed, so the module's own tests still run on
a bare Python like every other module in the tree.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from mcp_bridge.config import BridgeConfig, InstancePlan, ServerConfig, resolve_instance
from mcp_bridge.manager import BridgeManager, build_bindings
from mcp_bridge.server import apply_bindings, build_app, high_risk_notice, make_tool_spec

from helpers import Applier, ClientRegistry, FakeClient, RecordingLogger, stdio_config, tool

pytest.importorskip("vade_sdk", reason="vade-sdk is required for the adapter tests")

from vade_sdk import ToolError  # noqa: E402


def one_server_config(**overrides) -> BridgeConfig:
    return BridgeConfig(servers=(stdio_config("fake", **overrides),))


def plan_for(config: BridgeConfig, name: str = "fake") -> InstancePlan:
    return InstancePlan(f"mcp-bridge-{name}", config.servers, "split", name)


async def add_preflight_tools(app, manager) -> None:
    await manager.preflight()
    for binding in manager.bindings:
        app.add_tool(make_tool_spec(binding, manager))


class FakeTransport:
    def __init__(self, *, reject: bool = False) -> None:
        self.requests: list[tuple[str, dict]] = []
        self.reject = reject

    async def request(self, method: str, payload: dict, timeout: float = 0) -> dict:
        self.requests.append((method, payload))
        if self.reject:
            raise ToolError("MANIFEST_INVALID", "core said no")
        return {"accepted": True, "cap_epoch": len(self.requests)}


def test_committed_manifest_matches_the_generator():
    committed = json.loads((Path(__file__).resolve().parents[1] / "manifest.json").read_text(encoding="utf-8"))
    app, _manager = build_app(BridgeConfig(servers=()), InstancePlan("main", (), "split", "all"))
    assert app.manifest() == committed


def test_zero_tool_manifest_is_valid_for_this_dynamic_module():
    config = BridgeConfig(servers=())
    plan = InstancePlan("main", (), "split", "all")
    app, _manager = build_app(config, plan)
    assert app.manifest()["capabilities"]["tools"] == []
    assert app.check() == []  # the one documented override
    assert json.loads(app.manifest_json())["module_id"] == "com.example.mcp-bridge"


async def test_build_app_registers_discovered_tools_with_split_instance_id():
    config = one_server_config()
    app, manager = build_app(config, plan_for(config))
    await add_preflight_tools(app, manager)
    assert app.instance_id == "mcp-bridge-fake"
    assert app.tool_names[0] == "s_fake_delete_all"
    assert "s_fake_echo" in app.tool_names
    assert app.check() == []


async def test_upstream_schema_reaches_the_manifest_verbatim():
    config = one_server_config()
    app, manager = build_app(config, plan_for(config))
    await add_preflight_tools(app, manager)
    spec = app.tool("s_fake_echo")
    assert spec.input_schema["properties"]["text"] == {"type": "string", "description": "text to echo"}
    assert spec.input_schema["required"] == ["text"]
    assert spec.input_schema["additionalProperties"] is False
    assert spec.risk == "high"  # no tool_risk entry => unknown is high


async def test_manifest_and_logs_never_contain_credentials(monkeypatch):
    token = "tok-" + "x" * 24
    monkeypatch.setenv("BRIDGE_TEST_TOKEN", token)
    server = stdio_config("fake")
    server = ServerConfig(
        name=server.name,
        transport=server.transport,
        command=server.command,
        env_from={"BRIDGE_TEST_CHILD": "BRIDGE_TEST_TOKEN"},
        risk_default="high",
    )
    config = BridgeConfig(servers=(server,))
    logger = RecordingLogger()
    app, manager = build_app(config, plan_for(config), logger=logger)
    await add_preflight_tools(app, manager)
    assert token not in app.manifest_json()
    assert token not in repr(config)
    assert token not in logger.text()
    assert "BRIDGE_TEST_TOKEN" in repr(server)  # names are fine; values are not


async def test_apply_bindings_sends_full_capabilities_update():
    config = one_server_config()
    app, manager = build_app(config, plan_for(config))
    transport = FakeTransport()
    app._transport = transport
    outcome = build_bindings(config.servers, {"fake": [tool("echo"), tool("delete-all")]})
    result = await apply_bindings(app, manager, outcome.bindings)
    assert result["cap_epoch"] == 1
    method, payload = transport.requests[0]
    assert method == "module/capabilities.update"
    names = [entry["name"] for entry in payload["capabilities"]["tools"]]
    assert names == ["s_fake_delete_all", "s_fake_echo"]
    assert app.tool_names == ("s_fake_delete_all", "s_fake_echo")


async def test_rejected_capabilities_update_keeps_the_old_table():
    config = one_server_config()
    app, manager = build_app(config, plan_for(config))
    transport = FakeTransport()
    app._transport = transport
    first = build_bindings(config.servers, {"fake": [tool("echo")]})
    await apply_bindings(app, manager, first.bindings)
    assert app.tool_names == ("s_fake_echo",)

    transport.reject = True
    second = build_bindings(config.servers, {"fake": [tool("other")]})
    with pytest.raises(ToolError) as excinfo:
        await apply_bindings(app, manager, second.bindings)
    assert excinfo.value.code == "MANIFEST_INVALID"
    assert app.tool_names == ("s_fake_echo",)  # old table still routable
    assert len(transport.requests) == 2


async def test_manager_start_and_tools_changed_update_the_live_app():
    config = one_server_config()
    app, manager = build_app(config, plan_for(config))
    transport = FakeTransport()
    app._transport = transport
    client = FakeClient(config.servers[0], [tool("echo")])
    manager._client_factory = ClientRegistry({"fake": client})
    await manager.start()
    try:
        assert app.tool_names == ("s_fake_echo",)
        assert len(transport.requests) == 1

        client.set_tools([tool("echo"), tool("extra")])
        deadline = asyncio.get_running_loop().time() + 2
        while asyncio.get_running_loop().time() < deadline and "s_fake_extra" not in app.tool_names:
            await asyncio.sleep(0.01)
        assert app.tool_names == ("s_fake_echo", "s_fake_extra")
        methods = [method for method, _ in transport.requests]
        assert methods.count("module/capabilities.update") == 2
    finally:
        await manager.stop()


async def test_split_instance_apps_do_not_share_tools():
    kb = ServerConfig(name="kb", transport="stdio", command=("x",))
    gh = ServerConfig(name="gh", transport="stdio", command=("x",))
    config = BridgeConfig(servers=(kb, gh))
    plan_kb = resolve_instance(config, "kb")
    plan_gh = resolve_instance(config, "gh")
    app_kb, manager_kb = build_app(config, plan_kb)
    app_gh, manager_gh = build_app(config, plan_gh)
    registry = ClientRegistry(
        {
            "kb": FakeClient(kb, [tool("recall")]),
            "gh": FakeClient(gh, [tool("pr")]),
        }
    )
    manager_kb._client_factory = registry
    manager_gh._client_factory = registry
    await add_preflight_tools(app_kb, manager_kb)
    await add_preflight_tools(app_gh, manager_gh)
    assert app_kb.instance_id == "mcp-bridge-kb"
    assert app_gh.instance_id == "mcp-bridge-gh"
    assert app_kb.tool_names == ("s_kb_recall",)
    assert app_gh.tool_names == ("s_gh_pr",)


async def test_high_risk_tool_call_reaches_the_upstream():
    config = one_server_config()
    app, manager = build_app(config, plan_for(config))
    await add_preflight_tools(app, manager)
    envelope = await app.call_tool("s_fake_delete_all", {})
    assert envelope["ok"] is True
    assert envelope["result"]["text"] == "deleted everything"
    assert envelope["result"]["parts"] == []


async def test_sixty_five_tools_are_rejected_and_old_table_survives():
    config = BridgeConfig(servers=(ServerConfig(name="fake", transport="stdio", command=("x",)),))
    app, manager = build_app(config, plan_for(config))
    old = build_bindings(config.servers, {"fake": [tool("echo")]}).bindings
    await apply_bindings(app, manager, old)  # local table, no transport needed
    assert app.tool_names == ("s_fake_echo",)

    too_many = build_bindings(
        config.servers,
        {"fake": [tool(f"t{index:03d}") for index in range(65)]},
        max_tools=65,  # bypass the config cap to exercise the SDK/core guard
    )
    assert len(too_many.bindings) == 65
    with pytest.raises(ValueError):
        await apply_bindings(app, manager, too_many.bindings)
    assert app.tool_names == ("s_fake_echo",)


def test_standalone_high_risk_notice_is_explicit():
    config = BridgeConfig(servers=())
    app, _manager = build_app(config, InstancePlan("main", (), "split", "all"))
    notice = high_risk_notice(app, ["--standalone", "anything"])
    assert notice is None  # no such tool

    # Build a spec directly to avoid a subprocess just for this string.
    from vade_sdk import ToolSpec

    app.add_tool(
        ToolSpec(
            name="danger",
            fn=lambda: None,
            description="danger",
            risk="high",
            timeout_ms=1000,
        )
    )
    notice = high_risk_notice(app, ["--standalone", "danger"])
    assert notice is not None and "risk=high" in notice and "approval gate" in notice
    assert high_risk_notice(app, ["--standalone", "danger", "--args", "{}"])


async def test_tool_spec_proxy_signature_is_not_used_for_arguments():
    config = BridgeConfig(servers=())
    app, manager = build_app(config, InstancePlan("main", (), "split", "all"))
    binding = build_bindings(
        config.servers or (ServerConfig(name="fake", transport="stdio", command=("x",)),),
        {"fake": [tool("echo")]},
    ).bindings[0]
    spec = make_tool_spec(binding, manager)
    # The placeholder signature is replaced by the upstream schema, and the
    # callable accepts arbitrary upstream argument names.
    assert spec.input_schema["properties"] == {}
    assert spec.fn is not None
    import inspect

    assert inspect.iscoroutinefunction(spec.fn)


async def test_oversized_table_is_bounded_identically_before_registration_and_updates():
    config = BridgeConfig(servers=(ServerConfig(name="fake", transport="http"),), health_page=True)
    app, manager = build_app(config, plan_for(config), logger=RecordingLogger())
    # Individual schemas are all valid, but their combined declaration cannot
    # fit a frame. No actual upstream connection or executable tool is used.
    definitions = [
        {"name": f"label{i:02}", "description": "审阅",
         "inputSchema": {"type": "object", "properties": {
             "label": {"type": "string", "description": "字" * 5000},
         }}}
        for i in range(12)
    ]
    client = FakeClient(config.servers[0], definitions)
    manager._client_factory = ClientRegistry({"fake": client})
    initial = await manager.preflight()
    for binding in initial.bindings:
        app.add_tool(make_tool_spec(binding, manager))
    assert len(initial.bindings) == 4 and len(initial.truncated) == 8
    assert any("single-frame" in warning for warning in initial.warnings)
    assert app.tool_names == tuple(binding.proxy_name for binding in manager.bindings)
    assert all(entry["risk"] == "high" and entry["input_schema"] == definitions[0]["inputSchema"]
               for entry in app.manifest()["capabilities"]["tools"])

    def check_frame(method, manifest):
        message = {"jsonrpc": "2.0", "id": "f" * 64, "method": method, "params": manifest}
        assert len(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()) <= 65519

    check_frame("module/register", app.manifest())
    link = FakeTransport()
    app._transport = link
    client.set_tools(list(reversed(definitions)))
    assert not await manager.refresh()
    assert not link.requests
    client.set_tools(definitions[1:])
    assert await manager.refresh("list_changed")
    (method, updated), = link.requests
    assert method == "module/capabilities.update"
    check_frame(method, updated)
    assert app.manifest() == updated
    assert app.tool_names == tuple(binding.proxy_name for binding in manager.bindings)
    assert app.tool_names[0] == "s_fake_label01"
    await manager.stop()
