"""AC-21 observations and SDK heartbeats without sockets or upstream calls."""

from __future__ import annotations

import asyncio
import json

import pytest

from mcp_bridge import server
from mcp_bridge.config import BridgeConfig, ServerConfig, resolve_instance
from mcp_bridge.manager import BridgeManager
from mcp_bridge.upstream import UpstreamFailure


class HealthFixture:
    """Only connection state and a read-only empty discovery snapshot exist."""

    def __init__(self):
        self.connected = False
        self.connect_error = None
        self.probe_error = None
        self.eof_after_probe = False
        self.on_disconnect = None
        self.close_notice = False

    async def connect(self):
        if self.connect_error:
            raise UpstreamFailure(self.connect_error, "synthetic connect error")
        self.connected = True

    async def list_tools(self):
        if self.probe_error:
            raise UpstreamFailure(self.probe_error, "synthetic probe error")
        if self.eof_after_probe:
            self.lose()
        return []

    async def close(self):
        self.connected = False
        if self.close_notice:
            self.on_disconnect()

    def lose(self):
        self.connected = False
        self.on_disconnect()


class Log:
    def __init__(self):
        self.transitions = []

    def info(self, message, **fields):
        if message == "bridge upstream health changed":
            self.transitions.append(fields)

    warning = info


def fixture(*names, critical=(), aggregate=False, report_health=None):
    probes = {name: HealthFixture() for name in names}
    configs = tuple(
        ServerConfig(name=name, transport="http", critical=name in critical)
        for name in names
    )
    manager = BridgeManager(
        configs,
        client_factory=lambda cfg, _: probes[cfg.name],
        split_instance=not aggregate,
        logger=Log(),
        report_health=report_health,
    )
    return manager, probes


def seed_count(manager):
    # Opaque sentinel, not an actual tool, definition, executable or binding.
    manager._bindings = (object(),)
    manager._cap_epoch = 7


async def test_split_transport_loss_is_immediate_and_does_not_poison_a_sibling():
    target, probes = fixture("notes")
    other, _ = fixture("calendar")
    await target._discover_all()
    await other._discover_all()
    seed_count(target)
    before = other.status()
    assert before["state"] == target.status()["state"] == "ok"
    old = probes["notes"].on_disconnect
    probes["notes"].lose()
    assert target._wake.is_set()
    lost = target.status()
    assert lost["state"] == "offline"
    assert lost["tools"] == 1 and lost["cap_epoch"] == 7
    assert lost["upstreams"]["notes"] == {
        "connected": False, "tools": 0, "health": "offline",
        "reason": "transport_closed", "error": None,
    }
    assert other.status() == before and not other._wake.is_set()
    assert target._needs_retry()
    probes["notes"].lose()
    assert len(target.log.transitions) == 2
    probes["notes"].connect_error = "TIMEOUT"
    await target._discover_all()
    assert target.status()["state"] == "offline"
    probes["notes"].connect_error = None
    await target._discover_all()
    assert target.status()["state"] == "ok" and not target._needs_retry()
    target._wake.clear()
    old()  # a late callback from the preceding generation
    assert target.status()["state"] == "ok" and not target._wake.is_set()
    assert [row["state"] for row in target.log.transitions] == ["ok", "offline", "ok"]
    assert other.status() == before
    assert all(set(row) == {"upstream", "state", "previous", "reason"}
               for row in target.log.transitions)
    assert "synthetic" not in json.dumps(target.log.transitions)


@pytest.mark.parametrize("cached", [True, False])
async def test_connection_unreachable_is_not_masked_by_a_cached_table(cached):
    manager, probes = fixture("notes")
    if cached:
        seed_count(manager)
    probes["notes"].connect_error = "UNAVAILABLE"
    await manager._discover_all()
    assert manager.status()["state"] == "offline"
    assert manager.status()["tools"] == int(cached)
    assert manager.status()["upstreams"]["notes"]["reason"] == "unreachable"


@pytest.mark.parametrize("error", ["UNAVAILABLE", "PROTOCOL_MISMATCH", "TIMEOUT"])
async def test_failed_probe_on_live_transport_does_not_prove_disconnect(error):
    manager, probes = fixture("notes")
    await manager._discover_all()
    seed_count(manager)
    probes["notes"].probe_error = error
    await manager._discover_all()
    assert manager.status()["state"] == "degraded"
    assert manager.status()["upstreams"]["notes"]["reason"] == "probe_failed"
    assert manager.status()["tools"] == 1
    probes["notes"].probe_error = None
    await manager._discover_all()
    assert manager.status()["state"] == "ok"


async def test_timeout_before_first_observation_is_not_a_confirmed_loss():
    manager, probes = fixture("notes")
    assert manager.status()["state"] == "unknown"
    assert manager.status()["upstreams"]["notes"]["reason"] == "unobserved"
    probes["notes"].connect_error = "TIMEOUT"
    await manager._discover_all()
    assert manager.status()["state"] == "degraded"
    assert manager.status()["upstreams"]["notes"]["reason"] == "probe_failed"


async def test_late_success_does_not_erase_eof():
    manager, probes = fixture("notes")
    probes["notes"].eof_after_probe = True
    assert await manager._discover_all() == {}
    assert manager.status()["state"] == "offline"
    assert manager.status()["upstreams"]["notes"]["reason"] == "transport_closed"


async def test_preflight_and_controlled_shutdown_are_not_transport_failures():
    manager, probes = fixture("notes")
    probes["notes"].close_notice = True
    await manager.preflight()
    assert manager.status()["state"] == "unknown"
    assert not manager._wake.is_set()
    assert manager.log.transitions == []
    await manager._discover_all()
    assert manager.status()["state"] == "ok"
    delayed = probes["notes"].on_disconnect
    await manager.stop()
    delayed()
    assert manager.status()["state"] == "unknown"
    assert manager.status()["upstreams"]["notes"]["reason"] == "intentional_close"
    assert not any(row["state"] == "offline" for row in manager.log.transitions)


async def test_aggregate_keeps_critical_policy_and_exposes_each_source_separately():
    manager, probes = fixture("notes", "calendar", "drafts", critical={"notes"}, aggregate=True)
    await manager._discover_all()
    probes["drafts"].lose()
    assert manager.status()["state"] == "ok"
    assert manager.status()["upstreams"]["drafts"]["health"] == "offline"
    probes["notes"].lose()
    assert manager.status()["state"] == "degraded"
    assert manager.status()["upstreams"]["calendar"]["health"] == "ok"
    assert manager.status()["upstreams"]["notes"]["health"] == "offline"


@pytest.mark.parametrize("split", [False, True])
def test_one_upstream_build_uses_the_explicit_instance_plan(monkeypatch, split):
    class App:
        def __init__(self, **kwargs):
            self.log = Log()

    monkeypatch.setattr(server, "_make_sdk_app_class", lambda: App)
    config = BridgeConfig(
        servers=(ServerConfig(name="notes", transport="http"),),
        split_instances=split,
    )
    plan = resolve_instance(config, env={})
    _, manager = server.build_app(config, plan)
    assert manager._split_instance is split
    assert manager.status()["state"] == "unknown"


async def test_transport_loss_visible_before_callback_without_side_effects():
    manager, probes = fixture("notes")
    await manager._discover_all()
    seed_count(manager)
    probes["notes"].connected = False
    assert manager.status()["state"] == "offline"
    assert manager.status()["upstreams"]["notes"]["connected"] is False
    assert not manager._wake.is_set() and len(manager.log.transitions) == 1
    assert manager._states["notes"].connected is True  # projection only
    probes["notes"].on_disconnect()
    assert manager._wake.is_set() and len(manager.log.transitions) == 2


async def test_late_discovery_failure_after_stop_cannot_resurrect_offline():
    manager, probes = fixture("notes")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_failure():
        entered.set()
        await release.wait()
        raise UpstreamFailure("UNAVAILABLE", "late callback")

    probes["notes"].list_tools = delayed_failure
    pending = asyncio.create_task(manager._discover_all())
    await asyncio.wait_for(entered.wait(), timeout=1)
    await manager.stop()
    release.set()
    await asyncio.wait_for(pending, timeout=1)
    assert manager.status()["state"] == "unknown"
    assert manager.status()["upstreams"]["notes"]["reason"] == "intentional_close"
    assert manager.log.transitions == []


async def test_only_aggregate_enum_leaves_manager_and_preflight_is_silent():
    reports = []
    manager, probes = fixture(
        "notes", "calendar", "drafts", critical={"notes"}, aggregate=True,
        report_health=reports.append,
    )
    await manager.preflight()
    assert reports == ["unknown"]
    await manager._discover_all()
    probes["drafts"].lose()
    assert reports == ["unknown", "ok"]
    probes["notes"].lose()
    assert reports[-1] == "degraded"
    await manager._discover_all()
    await manager.stop()
    assert reports == ["unknown", "ok", "degraded", "ok", "unknown"]


async def test_bad_health_sink_cannot_break_discovery_or_leak_errors():
    def broken(status):
        raise RuntimeError("private upstream details")

    manager, probes = fixture("notes", report_health=broken)
    await manager._discover_all()
    seed_count(manager)
    probes["notes"].lose()
    assert manager.status()["state"] == "offline" and len(manager.bindings) == 1
    await manager._discover_all()
    assert manager.status()["state"] == "ok"
    assert manager._logged_warnings == {"service health reporting unavailable"}


def wired_manager(name):
    config = BridgeConfig(servers=(ServerConfig(name=name, transport="http"),))
    app, manager = server.build_app(config, resolve_instance(config, env={}))
    probe = HealthFixture()
    manager._client_factory = lambda *_: probe
    return app, manager, probe


async def test_legacy_sdk_keeps_local_health_and_does_not_fake_disconnect(monkeypatch):
    sdk = pytest.importorskip("vade_sdk")
    monkeypatch.delattr(sdk.ModuleApp, "set_service_health", raising=False)
    app, manager, probe = wired_manager("legacy")
    manifest = app.manifest()
    await manager._discover_all()
    probe.lose()
    assert manager.status()["state"] == "offline"
    assert app.manifest() == manifest and not app.draining


async def test_split_health_reaches_real_sdk_heartbeat_without_an_extra_rpc(monkeypatch):
    sdk = pytest.importorskip("vade_sdk")
    if not hasattr(sdk.ModuleApp, "set_service_health"):
        pytest.skip("legacy SDK has no heartbeat health field")
    from vade_sdk import transport

    monkeypatch.setattr(transport, "HEARTBEAT_S", 0)

    async def beat(app):
        client = transport.Client(app, "", None, None)
        sent = []

        async def capture(method, params, *, timeout):
            sent.append((method, params))
            client._closed.set()
            return {}

        client.request = capture
        await asyncio.wait_for(client._heartbeat_loop(), timeout=1)
        (method, params), = sent
        assert method == "module/heartbeat"
        assert set(params) == {"load", "inflight", "service_health"}
        return params["service_health"]

    target, manager, probe = wired_manager("notes")
    sibling, other, _ = wired_manager("calendar")
    assert "ui" not in target.manifest()
    assert await beat(target) == "unknown"
    await manager._discover_all()
    await other._discover_all()
    assert await beat(target) == await beat(sibling) == "ok"
    probe.lose()
    assert await beat(target) == "offline" and await beat(sibling) == "ok"
    await manager._discover_all()
    assert await beat(target) == "ok"
    probe.probe_error = "TIMEOUT"
    await manager._discover_all()
    assert await beat(target) == "degraded"
    await manager.stop()
    assert await beat(target) == "unknown" and await beat(sibling) == "ok"
