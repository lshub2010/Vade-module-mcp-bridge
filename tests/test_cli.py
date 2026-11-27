"""End-to-end CLI: the exact commands from M5 §九, through a subprocess."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from helpers import FAKE_SERVER

pytest.importorskip("vade_sdk", reason="vade-sdk is required to run the CLI")

import vade_sdk  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SDK_PATH = Path(vade_sdk.__file__).resolve().parent.parent


def run_cli(args, *, config: Path | None = None, extra_env: dict[str, str] | None = None, cwd: Path | None = None):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(SDK_PATH)])
    env.pop("BRIDGE_CONFIG", None)
    if config is not None:
        env["BRIDGE_CONFIG"] = str(config)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "mcp_bridge", *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        cwd=str(cwd or ROOT),
    )


def write_config(tmp_path: Path, *, servers: str, bridge: str = "split_instances = true") -> Path:
    path = tmp_path / "bridge.toml"
    path.write_text(
        f"""
[bridge]
{bridge}

{servers}
""",
        encoding="utf-8",
    )
    return path


def stdio_block(name: str, extra: str = "") -> str:
    return f"""
[[servers]]
name = "{name}"
transport = "stdio"
command = [{json.dumps(sys.executable)}, {json.dumps(str(FAKE_SERVER))}, "--stdio"{extra}]
risk_default = "high"
tool_risk = {{ echo = "low" }}
"""


def test_print_manifest_needs_no_config_and_allows_zero_tools(tmp_path):
    result = run_cli(["--print-manifest"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    assert manifest["module_id"] == "com.example.mcp-bridge"
    assert manifest["capabilities"]["tools"] == []


def test_check_accepts_the_zero_tool_manifest(tmp_path):
    result = run_cli(["--check"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["capabilities"]["tools"] == []


def test_standalone_proxies_to_the_stdio_upstream(tmp_path):
    config = write_config(tmp_path, servers=stdio_block("fake"))
    result = run_cli(
        ["--standalone", "s_fake_echo", "--args", '{"text":"hi"}'],
        config=config,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    payload = json.loads(result.stdout)
    assert payload == {"ok": True, "result": {"text": "echo: hi", "parts": [], "is_error": False, "truncated": False}}


def test_standalone_warns_when_the_tool_is_high_risk(tmp_path):
    config = write_config(tmp_path, servers=stdio_block("fake"))
    result = run_cli(["--standalone", "s_fake_delete_all", "--args", "{}"], config=config)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "risk=high" in result.stderr
    assert "approval" in result.stderr
    payload = json.loads(result.stdout)
    assert payload["result"]["text"] == "deleted everything"


def test_standalone_respects_explicit_tool_risk(tmp_path):
    # echo is mapped to low in the config: no warning, still callable.
    config = write_config(tmp_path, servers=stdio_block("fake"))
    result = run_cli(["--standalone", "s_fake_echo", "--args", '{"text":"x"}'], config=config)
    assert "risk=high" not in result.stderr


def test_aggregate_mode_serves_both_upstreams_from_one_instance(tmp_path):
    config = write_config(
        tmp_path,
        servers=stdio_block("kb") + stdio_block("gh"),
        bridge="split_instances = true",
    )
    result = run_cli(
        ["--standalone", "s_kb_echo", "--args", '{"text":"agg"}'],
        config=config,
        extra_env={"BRIDGE_UPSTREAM": "all"},
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["result"]["text"] == "echo: agg"


def test_missing_selector_is_a_readable_config_error(tmp_path):
    config = write_config(
        tmp_path,
        servers=stdio_block("kb") + stdio_block("gh"),
    )
    result = run_cli(["--standalone", "s_kb_echo"], config=config)
    assert result.returncode == 2
    assert "BRIDGE_UPSTREAM" in result.stderr
    assert "Traceback" not in result.stderr


def test_missing_config_is_a_readable_error(tmp_path):
    result = run_cli(["--standalone", "x"], cwd=tmp_path)
    assert result.returncode == 2
    assert "BRIDGE_CONFIG" in result.stderr
    assert "Traceback" not in result.stderr
