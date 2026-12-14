"""Manager rules: collisions, risk, dynamic update, rejection, retry, isolation."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from mcp_bridge.config import ServerConfig
from mcp_bridge.manager import BridgeManager, CallFailure, build_bindings
from mcp_bridge.upstream import UpstreamFailure

from helpers import Applier, ClientRegistry, FakeClient, RecordingLogger, tool


def server(name: str = "fake", **overrides) -> ServerConfig:
    values = {"name": name, "transport": "stdio", "command": ("true",), "timeout_ms": 2000}
    values.update(overrides)
    return ServerConfig(**values)


async def wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


def manager_for(servers, registry, applier=None, logger=None, **kwargs) -> BridgeManager:
    return BridgeManager(
        servers,
        apply=applier,
        client_factory=registry,
        poll_interval_s=kwargs.pop("poll_interval_s", 0.05),
        retry_interval_s=kwargs.pop("retry_interval_s", 0.02),
        logger=logger or RecordingLogger(),
        **kwargs,
    )


def test_build_bindings_resolves_names_and_risk_across_two_upstreams():
    outcome = build_bindings(
        [server("a"), server("b", tool_risk={"delete-all": "medium"})],
        {
            "a": [tool("echo"), tool("delete-all")],
            "b": [tool("echo"), tool("delete-all")],
        },
    )
    by_proxy = {binding.proxy_name: binding for binding in outcome.bindings}
    assert set(by_proxy) == {"s_a_echo", "s_a_delete_all", "s_b_echo", "s_b_delete_all"}
    assert by_proxy["s_a_delete_all"].risk == "high"  # unknown => high
    assert by_proxy["s_b_delete_all"].risk == "medium"  # explicit wins
    assert by_proxy["s_a_echo"].idempotent is False


def test_build_bindings_handles_sanitization_collisions_and_duplicates():
    outcome = build_bindings(
        [server("fake")],
        {"fake": [tool("same-tool"), tool("same.tool"), tool("echo"), tool("echo")]},
    )
    names = [binding.proxy_name for binding in outcome.bindings]
    assert names == ["s_fake_echo", "s_fake_same_tool", "s_fake_same_tool_2"]
    assert any("duplicate tool name" in warning for warning in outcome.warnings)


def test_build_bindings_truncates_at_64_and_reports():
    outcome = build_bindings(
        [server("srv")],
        {"srv": [tool(f"tool{index:03d}") for index in range(65)]},
    )
    assert len(outcome.bindings) == 64
    assert len(outcome.truncated) == 1
    assert outcome.truncated[0] == ("srv", "tool064")
    assert any("64-tool" in warning for warning in outcome.warnings)


def test_build_bindings_uses_upstream_annotations_only_when_trusted():
    outcome = build_bindings(
        [server("fake")],
        {
            "fake": [
                tool("safe", annotations={"readOnlyHint": True}),
                tool("danger", annotations={"destructiveHint": True}),
                tool("liar", annotations={"readOnlyHint": "true"}),
            ]
        },
    )
    risks = {binding.proxy_name: binding.risk for binding in outcome.bindings}
    assert risks == {"s_fake_safe": "low", "s_fake_danger": "high", "s_fake_liar": "high"}


async def test_start_publishes_full_table_and_skips_unchanged_polls():
    srv = server("a")
    client = FakeClient(srv, [tool("echo"), tool("delete-all")])
    applier = Applier()
    manager = manager_for([srv], ClientRegistry({"a": client}), applier)
    await manager.start()
    try:
        assert len(applier.calls) == 1
        assert [binding.proxy_name for binding in applier.calls[0]] == ["s_a_delete_all", "s_a_echo"]
        assert await manager.refresh("poll") is False
        assert len(applier.calls) == 1
    finally:
        await manager.stop()


async def test_tools_list_changed_publishes_a_full_update_once():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")])
    applier = Applier()
    manager = manager_for([srv], ClientRegistry({"a": client}), applier)
    await manager.start()
    try:
        assert len(applier.calls) == 1
        client.set_tools([tool("echo"), tool("extra")])
        await wait_until(lambda: len(applier.calls) == 2)
        assert [binding.proxy_name for binding in applier.calls[1]] == ["s_a_echo", "s_a_extra"]
        assert manager.cap_epoch == 2
    finally:
        await manager.stop()


async def test_rejected_update_keeps_old_table_and_retries():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")])
    applier = Applier()
    manager = manager_for([srv], ClientRegistry({"a": client}), applier)
    # No background loop here: the rejection/retry ordering must be exact.
    manager._running = True
    assert await manager.refresh("startup") is True
    try:
        old = manager.bindings
        assert old[0].proxy_name == "s_a_echo"
        applier.fail_times = 1
        client.set_tools([tool("other")])
        assert await manager.refresh("list_changed") is False
        assert manager.bindings == old  # old table still routable
        assert manager.status()["pending_retry"] is True
        # The very next refresh must retry the same table even though its
        # signature is unchanged since the rejection.
        assert await manager.refresh("retry") is True
        assert [binding.proxy_name for binding in manager.bindings] == ["s_a_other"]
        assert manager.status()["pending_retry"] is False
    finally:
        await manager.stop()


async def test_partial_upstream_outage_keeps_its_cached_tools_visible():
    a, b = server("a"), server("b")
    ca = FakeClient(a, [tool("echo")])
    cb = FakeClient(b, [tool("pr")])
    applier = Applier()
    manager = manager_for([a, b], ClientRegistry({"a": ca, "b": cb}), applier)
    manager._running = True  # exact ordering, no background refresh
    assert await manager.refresh("startup") is True
    try:
        assert [binding.proxy_name for binding in manager.bindings] == ["s_a_echo", "s_b_pr"]
        cb.list_error = UpstreamFailure("UNAVAILABLE", "b down")
        cb.fail_connect_times = 999
        assert await manager.refresh("poll") is False  # table unchanged
        assert [binding.proxy_name for binding in manager.bindings] == ["s_a_echo", "s_b_pr"]
        # The cached tool is still routable in name but fails honestly.
        with pytest.raises(CallFailure) as excinfo:
            await manager.invoke(manager.binding("s_b_pr"), {})
        assert excinfo.value.code == "UNAVAILABLE"
        assert (await manager.invoke(manager.binding("s_a_echo"), {}))["text"] == "a:echo"
    finally:
        await manager.stop()


async def test_all_upstreams_offline_never_publishes_empty_table():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")])
    applier = Applier()
    logger = RecordingLogger()
    manager = manager_for([srv], ClientRegistry({"a": client}), applier, logger=logger)
    await manager.start()
    try:
        old = manager.bindings
        client.list_error = UpstreamFailure("UNAVAILABLE", "a: refused")
        assert await manager.refresh("poll") is False
        assert manager.bindings == old
        assert len(applier.calls) == 1
        assert manager.status()["state"] == "degraded"
        assert any("keeping the old tool table" in record["message"] for record in logger.records)
    finally:
        await manager.stop()


async def test_reachable_but_empty_upstream_does_not_erase_the_table():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")])
    applier = Applier()
    manager = manager_for([srv], ClientRegistry({"a": client}), applier)
    await manager.start()
    try:
        old = manager.bindings
        client.tools = []
        assert await manager.refresh("poll") is False
        assert manager.bindings == old
        assert any("refusing to publish an empty table" in record["message"] for record in manager.log.records)
    finally:
        await manager.stop()


async def test_failed_start_registers_zero_tools_then_retries():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")], fail_connect_times=1)
    applier = Applier()
    manager = manager_for([srv], ClientRegistry({"a": client}), applier)
    await manager.start()
    try:
        assert applier.calls == []
        assert manager.status()["state"] == "offline"
        await wait_until(lambda: len(applier.calls) == 1)
        assert [binding.proxy_name for binding in manager.bindings] == ["s_a_echo"]
        assert manager.status()["state"] == "ok"
    finally:
        await manager.stop()


async def test_preflight_holds_tools_without_publishing():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")])
    applier = Applier()
    manager = manager_for([srv], ClientRegistry({"a": client}), applier)
    outcome = await manager.preflight()
    assert len(outcome.bindings) == 1
    assert applier.calls == []
    assert manager.bindings[0].proxy_name == "s_a_echo"


async def test_invoke_routes_to_the_right_upstream():
    a, b = server("a"), server("b")
    ca = FakeClient(a, [tool("echo")])
    cb = FakeClient(b, [tool("echo")])
    applier = Applier()
    manager = manager_for([a, b], ClientRegistry({"a": ca, "b": cb}), applier)
    await manager.start()
    try:
        by_proxy = {binding.proxy_name: binding for binding in manager.bindings}
        first = await manager.invoke(by_proxy["s_a_echo"], {"text": "1"})
        second = await manager.invoke(by_proxy["s_b_echo"], {"text": "2"})
        assert first["text"] == "a:echo"
        assert second["text"] == "b:echo"
        assert ca.calls == [("echo", {"text": "1"})]
        assert cb.calls == [("echo", {"text": "2"})]
    finally:
        await manager.stop()


async def test_invoke_redacts_credentials_from_upstream_errors(monkeypatch):
    srv = server("a", env_from={"BRIDGE_TEST_CHILD": "BRIDGE_TEST_TOKEN"})
    monkeypatch.setenv("BRIDGE_TEST_TOKEN", "token-value-xyz")
    client = FakeClient(srv, [tool("echo")], call_error=UpstreamFailure("UNAVAILABLE", "denied token-value-xyz"))
    manager = manager_for([srv], ClientRegistry({"a": client}), Applier())
    await manager.start()
    try:
        with pytest.raises(CallFailure) as excinfo:
            await manager.invoke(manager.bindings[0], {})
        assert excinfo.value.code == "UNAVAILABLE"
        assert "token-value-xyz" not in str(excinfo.value)
    finally:
        await manager.stop()


async def test_invoke_maps_timeout_and_unavailable():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")], call_error=UpstreamFailure("TIMEOUT", "slow"))
    manager = manager_for([srv], ClientRegistry({"a": client}), Applier())
    await manager.start()
    try:
        with pytest.raises(CallFailure) as excinfo:
            await manager.invoke(manager.bindings[0], {})
        assert excinfo.value.code == "TIMEOUT"
    finally:
        await manager.stop()


async def test_split_instances_are_isolated():
    kb, gh = server("kb"), server("gh")
    kb_client = FakeClient(kb, [tool("recall")])
    gh_client = FakeClient(gh, [tool("pr")])
    kb_manager = manager_for([kb], ClientRegistry({"kb": kb_client}), Applier())
    gh_manager = manager_for([gh], ClientRegistry({"gh": gh_client}), Applier())
    await kb_manager.start()
    await gh_manager.start()
    try:
        gh_binding = gh_manager.bindings[0]
        kb_client.list_error = UpstreamFailure("UNAVAILABLE", "kb is down")
        kb_client.fail_connect_times = 999
        await kb_manager.refresh("poll")
        assert kb_manager.status()["state"] == "degraded"
        with pytest.raises(CallFailure) as excinfo:
            await kb_manager.invoke(kb_manager.bindings[0], {})
        assert excinfo.value.code == "UNAVAILABLE"
        result = await gh_manager.invoke(gh_binding, {})
        assert result["text"] == "gh:pr"
        assert gh_manager.status()["state"] == "ok"
    finally:
        await kb_manager.stop()
        await gh_manager.stop()


async def test_real_stdio_split_managers_are_isolated_after_kill():
    from helpers import stdio_config

    kb_cfg, gh_cfg = stdio_config("kb"), stdio_config("gh")
    kb_manager = BridgeManager(
        (kb_cfg,), apply=Applier(), poll_interval_s=5, retry_interval_s=5, logger=RecordingLogger()
    )
    gh_manager = BridgeManager(
        (gh_cfg,), apply=Applier(), poll_interval_s=5, retry_interval_s=5, logger=RecordingLogger()
    )
    # No background loop: kill + assert must not race an automatic reconnect.
    kb_manager._running = True
    gh_manager._running = True
    try:
        await kb_manager.refresh("startup")
        await gh_manager.refresh("startup")
        kb_client: Any = kb_manager._clients["kb"]
        proc = getattr(kb_client, "_proc", None)
        assert proc is not None
        proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=3)
        for _ in range(50):
            if not kb_client.connected:
                break
            await asyncio.sleep(0.02)
        kb_binding = next(binding for binding in kb_manager.bindings if binding.tool == "echo")
        gh_binding = next(binding for binding in gh_manager.bindings if binding.tool == "echo")
        with pytest.raises(CallFailure) as excinfo:
            await kb_manager.invoke(kb_binding, {"text": "kb"})
        assert excinfo.value.code == "UNAVAILABLE"
        result = await gh_manager.invoke(gh_binding, {"text": "gh"})
        assert result["text"] == "echo: gh"
        assert gh_manager.status()["state"] == "ok"
    finally:
        await kb_manager.stop()
        await gh_manager.stop()


async def test_status_treats_only_critical_upstreams_as_degrading():
    critical = server("critical", critical=True)
    other = server("other")
    c1 = FakeClient(critical, [tool("a")])
    c2 = FakeClient(other, [tool("b")])
    manager = manager_for([critical, other], ClientRegistry({"critical": c1, "other": c2}), Applier())
    await manager.start()
    try:
        assert manager.status()["state"] == "ok"
        c2.list_error = UpstreamFailure("UNAVAILABLE", "other down")
        c2.fail_connect_times = 999
        await manager.refresh("poll")
        assert manager.status()["state"] == "ok"  # non-critical
        c1.list_error = UpstreamFailure("UNAVAILABLE", "critical down")
        c1.fail_connect_times = 999
        await manager.refresh("poll")
        assert manager.status()["state"] == "degraded"
    finally:
        await manager.stop()


async def test_manager_logs_carry_upstream_and_no_arguments():
    srv = server("a")
    client = FakeClient(srv, [tool("echo")])
    logger = RecordingLogger()
    manager = manager_for([srv], ClientRegistry({"a": client}), Applier(), logger=logger)
    await manager.start()
    try:
        await manager.invoke(manager.bindings[0], {"text": "do-not-log-me"})
        calls = [record for record in logger.records if record["message"] == "upstream call ok"]
        assert calls and calls[0]["upstream"] == "a"
        assert "do-not-log-me" not in logger.text()
    finally:
        await manager.stop()


async def test_bridge_result_fits_c01_with_escaped_content_and_metadata():
    import json
    from mcp_bridge.tools import MAX_WIRE_RESULT_BYTES

    srv = server("notes")
    source = '🌏\t"\\\n\x01' * 35_000
    client = FakeClient(srv, [tool("read")])

    async def canned(name, arguments, timeout=None):
        return {"content": [
            {"type": "text", "text": source},
            {"type": "image", "mimeType": "image/png", "data": "AAAA"},
        ]}

    client.call_tool = canned
    manager = manager_for([srv], ClientRegistry({"notes": client}))
    await manager.preflight()
    result = await manager.invoke(manager.bindings[0], {})
    assert result["truncated"] and len(result["text"]) > 100
    assert source.startswith(result["text"])
    assert result["parts"] == [{"type": "image", "mime": "image/png", "size": 3}]
    assert len(json.dumps(result, ensure_ascii=False).encode()) <= MAX_WIRE_RESULT_BYTES
    envelope = {"jsonrpc": "2.0", "id": "f" * 32, "result": {"ok": True, "result": result}}
    assert len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()) <= 65519
