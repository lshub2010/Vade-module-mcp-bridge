"""D112 setup-only profile is opt-in and has no upstream side effects."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from mcp_bridge import __main__ as entry, server

SETUP = b'{"format":1,"mode":"setup-only"}'


@pytest.mark.parametrize("raw", [
    b"", None, bytearray(SETUP), SETUP.decode(), SETUP + b"\n\n", SETUP + b" ",
    b'{"format":1,"mode":"live"}', b'{"format":true,"mode":"setup-only"}',
    b'{"format":1,"mode":"setup-only","mode":"setup-only"}',
    b'{"format":1,"mode":"setup-only","upstream":"other"}',
])
def test_exact_profile_only(raw, monkeypatch):
    monkeypatch.setenv("VADE_INSTANCE_ID", "main")
    monkeypatch.setattr(entry, "_setup_only_app", lambda: pytest.fail("app constructed"))
    with pytest.raises(ValueError, match="^unsupported bridge profile$"):
        entry.run_public_profile(raw)


@pytest.mark.parametrize("instance", [None, "", "mcp-bridge-all", "mcp-bridge-kb"])
def test_never_use_other_instance(instance, monkeypatch):
    if instance is None:
        monkeypatch.delenv("VADE_INSTANCE_ID", raising=False)
    else:
        monkeypatch.setenv("VADE_INSTANCE_ID", instance)
    monkeypatch.setattr(entry, "_setup_only_app", lambda: pytest.fail("app constructed"))
    with pytest.raises(ValueError, match="^unsupported bridge setup instance$"):
        entry.run_public_profile(SETUP)


@pytest.mark.parametrize("raw", [SETUP, SETUP + b"\n"])
def test_only_static_setup_guide(raw, monkeypatch):
    sdk = pytest.importorskip("vade_sdk")
    monkeypatch.setenv("VADE_INSTANCE_ID", "main")
    monkeypatch.setenv("BRIDGE_CONFIG", "unused.toml")
    monkeypatch.setenv("BRIDGE_UPSTREAM", "unused")
    monkeypatch.setattr(sys, "argv", ["mcp_bridge", "--help"])
    monkeypatch.setattr(server, "BridgeManager", lambda *a, **k: pytest.fail("manager constructed"))
    monkeypatch.setattr(server, "load_config", lambda *a, **k: pytest.fail("config read"))
    seen = []

    def fake_run(app, argv):
        assert argv == []
        assert app.check() == []
        payload = app.manifest()
        [page] = payload.pop("ui")["pages"]
        assert page["id"] == "bridge_setup" and "无上游" in page["title"]
        assert set(page) == {"id", "title", "version", "schema"}
        assert page["schema"]["type"] == "column"
        assert set(page["schema"]) == {"type", "props", "children"}
        assert page["schema"]["props"] == {"gap": "m"}
        lines = page["schema"]["children"]
        assert all(row == {"type": "text", "props": {"text": row["props"]["text"]}} for row in lines)
        text = "".join(row["props"]["text"] for row in lines)
        assert "工具数为 0" in text and "独立部署" in text and "撤销" in text
        assert "unused" not in text
        assert not payload["capabilities"]["tools"]
        assert payload == json.loads((Path(__file__).parents[1] / "manifest.json").read_bytes())
        seen.append(True)
        return 13

    monkeypatch.setattr(sdk.ModuleApp, "run", fake_run)
    assert entry.run_public_profile(raw) == 13
    assert seen == [True]
