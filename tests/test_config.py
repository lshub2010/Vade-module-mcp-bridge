"""Config parsing, credential hygiene and D39 instance selection."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from mcp_bridge.config import (
    BridgeConfig,
    ConfigError,
    InstancePlan,
    instance_id_for,
    load_config,
    load_config_file,
    parse_config,
    resolve_instance,
    secret_values,
)

BASE = """
[bridge]
split_instances = true
instance_prefix = "mcp-bridge"
max_tools = 64
poll_interval_s = 300
retry_interval_s = 30

[[servers]]
name = "kb"
transport = "http"
url = "https://kb.internal/mcp"
headers_env = { Authorization = "KB_MCP_AUTH" }
risk_default = "high"
tool_risk = { recall = "low", forget = "high" }

[[servers]]
name = "gh"
transport = "stdio"
command = ["python", "gh_mcp.py"]
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "bridge.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_parse_and_load_full_config(tmp_path):
    path = write(tmp_path, BASE)
    config = load_config_file(path)
    assert config.source == path
    assert config.names == ("kb", "gh")
    kb = config.server("kb")
    assert kb.transport == "http"
    assert kb.headers_env == {"Authorization": "KB_MCP_AUTH"}
    assert kb.tool_risk == {"recall": "low", "forget": "high"}
    assert kb.risk_default == "high"
    assert config.server("gh").command == ("python", "gh_mcp.py")


def test_unknown_keys_fail_loudly(tmp_path):
    text = BASE.replace("split_instances = true", "split_instance = true")
    with pytest.raises(ConfigError) as excinfo:
        load_config_file(write(tmp_path, text))
    assert "split_instance" in str(excinfo.value)

    with pytest.raises(ConfigError) as excinfo:
        parse_config({"servers": [{"name": "kb", "transport": "http", "url": "http://x", "nope": 1}]})
    assert "nope" in str(excinfo.value)


def test_bad_server_names_and_transports_rejected():
    with pytest.raises(ConfigError):
        parse_config({"servers": [{"name": "KB", "transport": "http", "url": "http://x"}]})
    with pytest.raises(ConfigError):
        parse_config({"servers": [{"name": "kb", "transport": "carrier-pigeon", "url": "http://x"}]})
    with pytest.raises(ConfigError):
        parse_config({"servers": [{"name": "kb", "transport": "stdio", "command": []}]})
    with pytest.raises(ConfigError):
        parse_config({"servers": [{"name": "kb", "transport": "http", "url": "ftp://x"}]})


def test_url_with_userinfo_is_rejected():
    with pytest.raises(ConfigError) as excinfo:
        parse_config(
            {"servers": [{"name": "kb", "transport": "http", "url": "https://user:pw@kb/mcp"}]}
        )
    assert "credentials" in str(excinfo.value)


def test_headers_env_must_hold_env_var_names_not_values():
    with pytest.raises(ConfigError):
        parse_config(
            {
                "servers": [
                    {
                        "name": "kb",
                        "transport": "http",
                        "url": "https://kb/mcp",
                        "headers_env": {"Authorization": "Bearer abc"},
                    }
                ]
            }
        )


def test_transport_specific_credential_channels_are_enforced():
    with pytest.raises(ConfigError) as excinfo:
        parse_config(
            {
                "servers": [
                    {
                        "name": "s",
                        "transport": "stdio",
                        "command": ["x"],
                        "headers_env": {"Authorization": "TOKEN"},
                    }
                ]
            }
        )
    assert "env_from" in str(excinfo.value)
    with pytest.raises(ConfigError):
        parse_config(
            {
                "servers": [
                    {
                        "name": "h",
                        "transport": "http",
                        "url": "https://h/mcp",
                        "env_from": {"TOKEN": "TOKEN"},
                    }
                ]
            }
        )


def test_tool_risk_values_are_validated():
    with pytest.raises(ConfigError):
        parse_config(
            {
                "servers": [
                    {
                        "name": "kb",
                        "transport": "stdio",
                        "command": ["x"],
                        "tool_risk": {"recall": "none"},
                    }
                ]
            }
        )


def test_instance_ids_normalize_underscores():
    config = parse_config(
        {
            "servers": [
                {"name": "my_kb", "transport": "stdio", "command": ["x"]},
                {"name": "gh", "transport": "stdio", "command": ["x"]},
            ]
        }
    )
    plan = resolve_instance(config, selector="my_kb")
    assert plan.instance_id == "mcp-bridge-my-kb"
    assert plan.mode == "split"
    assert plan.names == ("my_kb",)


def test_instance_collision_my_kb_vs_my_hyphen_kb_is_a_startup_error():
    with pytest.raises(ConfigError) as excinfo:
        parse_config(
            {
                "servers": [
                    {"name": "my_kb", "transport": "stdio", "command": ["x"]},
                    {"name": "my-kb", "transport": "stdio", "command": ["x"]},
                ]
            }
        )
    message = str(excinfo.value)
    assert "mcp-bridge-my-kb" in message
    assert "refusing to silently disambiguate" in message


def test_split_requires_selector_with_multiple_upstreams():
    config = parse_config(
        {
            "servers": [
                {"name": "kb", "transport": "stdio", "command": ["x"]},
                {"name": "gh", "transport": "stdio", "command": ["x"]},
            ]
        }
    )
    with pytest.raises(ConfigError) as excinfo:
        resolve_instance(config, selector=None, env={})
    assert "BRIDGE_UPSTREAM" in str(excinfo.value)
    single = parse_config({"servers": [{"name": "only", "transport": "stdio", "command": ["x"]}]})
    assert resolve_instance(single, selector=None, env={}).instance_id == "mcp-bridge-only"


def test_selector_all_and_env_are_supported():
    config = parse_config(
        {
            "servers": [
                {"name": "kb", "transport": "stdio", "command": ["x"]},
                {"name": "gh", "transport": "stdio", "command": ["x"]},
            ]
        }
    )
    plan = resolve_instance(config, selector=None, env={"BRIDGE_UPSTREAM": "all"})
    assert plan.instance_id == "mcp-bridge-all"
    assert plan.mode == "aggregate"
    assert plan.names == ("kb", "gh")

    selected = resolve_instance(config, selector=None, env={"BRIDGE_UPSTREAM": "gh"})
    assert selected.instance_id == "mcp-bridge-gh"
    assert selected.names == ("gh",)


def test_unknown_selector_names_known_upstreams():
    config = parse_config({"servers": [{"name": "kb", "transport": "stdio", "command": ["x"]}]})
    with pytest.raises(ConfigError) as excinfo:
        resolve_instance(config, selector="nope")
    assert "known: [kb]" in str(excinfo.value)


def test_split_false_forces_aggregate_and_conflicts_with_specific_selector():
    config = parse_config(
        {
            "bridge": {"split_instances": False},
            "servers": [
                {"name": "kb", "transport": "stdio", "command": ["x"]},
                {"name": "gh", "transport": "stdio", "command": ["x"]},
            ],
        }
    )
    plan = resolve_instance(config, selector=None)
    assert plan.instance_id == "mcp-bridge-all"
    assert plan.mode == "aggregate"
    with pytest.raises(ConfigError):
        resolve_instance(config, selector="kb")


def test_load_config_uses_env_and_reports_missing(tmp_path, monkeypatch):
    path = write(tmp_path, BASE)
    config = load_config(env={"BRIDGE_CONFIG": str(path)})
    assert config is not None and config.names == ("kb", "gh")
    with pytest.raises(ConfigError):
        load_config(env={"BRIDGE_CONFIG": str(tmp_path / "absent.toml")})
    assert load_config(env={"BRIDGE_CONFIG": ""}, required=False) is None


def test_secret_values_are_read_from_env_and_not_stored_on_config(tmp_path, monkeypatch):
    path = write(tmp_path, BASE)
    config = load_config(env={"BRIDGE_CONFIG": str(path)})
    monkeypatch.setenv("KB_MCP_AUTH", "Bearer super-secret-token")
    assert secret_values(config) == ("Bearer super-secret-token",)
    assert "super-secret-token" not in repr(config)
    assert "super-secret-token" not in path.read_text(encoding="utf-8")
    # Only the env var *name* appears anywhere in config.
    assert config.server("kb").headers_env["Authorization"] == "KB_MCP_AUTH"


def test_instance_prefix_length_is_checked():
    with pytest.raises(ConfigError):
        parse_config(
            {
                "bridge": {"instance_prefix": "p" * 40},
                "servers": [{"name": "kb", "transport": "stdio", "command": ["x"]}],
            }
        )


def test_example_config_is_valid():
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    if not example.is_file():
        pytest.skip("config.example.toml not written yet")
    config = load_config_file(example)
    assert config.servers
    assert config.server("kb") is not None
