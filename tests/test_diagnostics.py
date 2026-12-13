"""C-19 self-report only. No endpoints, processes, probes or tool calls."""

from __future__ import annotations

import json

import pytest

from mcp_bridge import diagnostics
from mcp_bridge.config import ConfigError, parse_config, resolve_instance
from mcp_bridge.server import build_app

pytest.importorskip("vade_sdk")
from vade_sdk import ToolError, ToolSpec  # noqa: E402

PAGE = {"page_id": "bridge_health"}


def fixture(**options):
    raw = {
        "bridge": options,
        "servers": [
            {"name": name, "url": "http://127.0.0.1:1/unused", "transport": "http"}
            for name in ("privatealias", "other")
        ],
    }
    config = parse_config(raw)
    return build_app(config, resolve_instance(config, "privatealias", env={}))


@pytest.mark.parametrize("value", ["true", 1, 0, None, {}])
def test_config_requires_an_actual_bool(value):
    with pytest.raises(ConfigError, match="health_page"):
        fixture(health_page=value)


async def test_no_page_or_reader_without_explicit_opt_in():
    for app, _ in [fixture(), fixture(health_page=False)]:
        assert "ui" not in app.manifest()
        with pytest.raises(ToolError) as err:
            await app.dispatch_rpc("state/get", PAGE)
        assert err.value.code == "NOT_FOUND"


async def test_static_schema_has_no_actions_or_extra_roots():
    app, manager = fixture(health_page=True)
    original = manager.status()
    before = app.manifest()
    page, = before["ui"]["pages"]
    assert page["id"] == PAGE["page_id"] and page["version"] == 1
    refs = []

    def visit(node):
        assert set(node) <= {"type", "data_ref", "props", "children"}
        assert node["type"] in {"text", "row", "column"}
        if "data_ref" in node:
            refs.append(node["data_ref"])
        for child in node.get("children", []):
            visit(child)

    visit(page["schema"])
    assert refs == ["page.state.health", "page.state.connected", "page.state.total"]
    assert "privatealias" not in json.dumps(page)
    result = await app.dispatch_rpc("state/get", PAGE)
    assert set(result) == {"state", "rev"}
    assert result["state"] == {"health": "待确认", "connected": 0, "total": 1}
    assert 0 < result["rev"] < 2**53
    assert app.manifest() == before and manager.status() == original
    assert not manager.running and not manager._wake.is_set()


@pytest.mark.parametrize("params,code", [
    ({}, "INVALID_ARGUMENT"),
    ({"page_id": []}, "INVALID_ARGUMENT"),
    ({"page_id": "unknown"}, "NOT_FOUND"),
    ({**PAGE, "instance_id": "other"}, "INVALID_ARGUMENT"),
])
async def test_reject_unknown_or_extra_parameters_before_reading(params, code, monkeypatch):
    app, manager = fixture(health_page=True)
    monkeypatch.setattr(manager, "status", lambda: pytest.fail("invalid query reached reader"))
    with pytest.raises(ToolError) as err:
        await app.dispatch_rpc("state/get", params)
    assert err.value.code == code


async def test_allowlist_revisions_and_isolation(monkeypatch):
    app, manager = fixture(health_page=True)
    original = {
        "state": "ok", "tools": 123, "pending_retry": False, "error": "private",
        "upstreams": {
            "private": {"connected": True, "tools": 8, "reason": "private", "error": "private"},
            "other": {"connected": False, "endpoint": "private"},
        },
    }
    monkeypatch.setattr(manager, "status", lambda: original)
    times = iter([5_000, 4_000, 3_000, 2_000])
    monkeypatch.setattr(diagnostics.time, "time_ns", lambda: next(times))
    previous = 0
    for raw, expected in (("ok", "正常"), ("degraded", "降级"), ("offline", "离线"), ("private", "待确认")):
        original["state"] = raw
        answer = await app.dispatch_rpc("state/get", PAGE)
        assert answer["state"] == {"health": expected, "connected": 1, "total": 2}
        assert answer["rev"] > previous and "private" not in json.dumps(answer)
        previous = answer["rev"]
        original["error"] += "!"
        # Neither the raw error nor mutation of an earlier reply changes the revision.
        answer["state"]["connected"] = 999
        fresh = await app.dispatch_rpc("state/get", PAGE)
        assert fresh["rev"] == previous and fresh["state"]["connected"] == 1


async def test_snapshot_exception_is_not_echoed(monkeypatch):
    app, manager = fixture(health_page=True)

    def broken():
        raise RuntimeError("private")

    monkeypatch.setattr(manager, "status", broken)
    with pytest.raises(ToolError) as err:
        await app.dispatch_rpc("state/get", PAGE)
    assert err.value.code == "UNSUPPORTED" and "private" not in str(err.value)


async def test_first_registration_and_atomic_update_prioritize_tool_table_over_optional_page():
    app, _ = fixture(health_page=True)

    def never_called():
        raise AssertionError("declaration only")

    # Plain declarations only. Simulate an otherwise valid near-limit manifest.
    specs = []
    for i in range(4):
        spec = ToolSpec(f"label{i}", never_called, "Declaration only", risk="high")
        object.__setattr__(spec, "input_schema", {"type": "object", "description": "x" * 15_940})
        specs.append(spec)
        app.add_tool(spec)
    initial = app.manifest()
    bare = fixture()[0]
    bare.add_tools(specs)
    assert initial == bare.manifest() and len(initial["capabilities"]["tools"]) == 4
    size = len(json.dumps(initial, ensure_ascii=False, separators=(",", ":")).encode())
    assert size + 256 < app.max_payload < size + 256 + len(json.dumps(diagnostics.health_page()))

    class Capture:
        async def request(self, method, payload, timeout):
            assert method == "module/capabilities.update"
            assert payload == initial
            return {"accepted": True, "cap_epoch": 2}

    app._transport = Capture()
    await app.replace_tools(specs)
    assert len(app.tool_names) == 4
    app._transport = None
    await app.replace_tools([])
    assert app.manifest()["ui"]["pages"] == [diagnostics.health_page()]
