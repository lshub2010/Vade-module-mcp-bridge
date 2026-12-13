"""Bridge configuration and instance selection (pure, no SDK import).

Credentials never live in this file: `headers_env` / `env_from` hold **names**
of environment variables, and the values are read at connection time. A config
object can therefore be logged or repr'd without leaking a token.

Instance selection is the D39 rule — one upstream, one process, one
`instance_id` — implemented without touching the SDK's frozen CLI:

    BRIDGE_UPSTREAM=kb  python -m mcp_bridge --core wss://core:8443
    BRIDGE_UPSTREAM=all python -m mcp_bridge --core wss://core:8443

`bridge.split_instances = false` is the documented aggregate mode and is
equivalent to `BRIDGE_UPSTREAM=all`; asking for a single upstream while
`split_instances = false` is a contradiction and fails at startup instead of
silently ignoring one of the two settings.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from .tools import RISKS

__all__ = [
    "ConfigError",
    "ServerConfig",
    "BridgeConfig",
    "InstancePlan",
    "load_config",
    "load_config_file",
    "parse_config",
    "resolve_instance",
    "instance_id_for",
    "secret_values",
    "DEFAULT_CONFIG_PATH",
]

DEFAULT_CONFIG_PATH = "bridge.toml"

#: Upstream aliases. `-` is accepted because the instance-collision rule in M5
#: (`my_kb` and `my-kb` both mapping to `mcp-bridge-my-kb`) only makes sense if
#: both can be configured; the alias is never exposed to the LLM (tool names and
#: instance ids are normalized separately).
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,15}$")
INSTANCE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]*$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
TRANSPORTS = ("stdio", "http")

_BRIDGE_KEYS = {
    "split_instances",
    "instance_prefix",
    "max_tools",
    "max_timeout_ms",
    "poll_interval_s",
    "retry_interval_s",
    "health_page",
}
_SERVER_KEYS = {
    "name",
    "transport",
    "command",
    "cwd",
    "url",
    "headers_env",
    "env_from",
    "risk_default",
    "tool_risk",
    "timeout_ms",
    "connect_timeout_ms",
    "critical",
}


class ConfigError(ValueError):
    """A configuration mistake the operator must fix, with a readable path."""


@dataclass(frozen=True)
class ServerConfig:
    name: str
    transport: str
    command: tuple[str, ...] = ()
    cwd: str | None = None
    url: str | None = None
    headers_env: Mapping[str, str] = field(default_factory=dict)
    env_from: Mapping[str, str] = field(default_factory=dict)
    risk_default: str = "high"
    tool_risk: Mapping[str, str] = field(default_factory=dict)
    timeout_ms: int = 30_000
    connect_timeout_ms: int = 10_000
    critical: bool = False

    @property
    def call_timeout_s(self) -> float:
        return self.timeout_ms / 1000.0

    @property
    def connect_timeout_s(self) -> float:
        return self.connect_timeout_ms / 1000.0


@dataclass(frozen=True)
class BridgeConfig:
    servers: tuple[ServerConfig, ...]
    split_instances: bool = True
    instance_prefix: str = "mcp-bridge"
    max_tools: int = 64
    max_timeout_ms: int = 600_000
    poll_interval_s: float = 300.0
    retry_interval_s: float = 30.0
    source: Path | None = None
    health_page: bool = False

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(server.name for server in self.servers)

    def server(self, name: str) -> ServerConfig | None:
        for server in self.servers:
            if server.name == name:
                return server
        return None


@dataclass(frozen=True)
class InstancePlan:
    instance_id: str
    servers: tuple[ServerConfig, ...]
    mode: str  # "split" | "aggregate"
    selector: str  # server name or "all"

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(server.name for server in self.servers)


def instance_id_for(prefix: str, server: str) -> str:
    """`mcp-bridge` + `my_kb` -> `mcp-bridge-my-kb` (instance ids forbid `_`)."""
    return f"{prefix}-{server.replace('_', '-')}"


def _require_type(value: Any, kind: type | tuple[type, ...], where: str) -> Any:
    if not isinstance(value, kind):
        names = kind.__name__ if isinstance(kind, type) else "/".join(t.__name__ for t in kind)
        raise ConfigError(f"{where}: expected {names}, got {type(value).__name__}")
    return value


def _mapping_of_strings(value: Any, where: str) -> dict[str, str]:
    value = _require_type(value, Mapping, where)
    result: dict[str, str] = {}
    for key, raw in value.items():
        if not isinstance(key, str) or not isinstance(raw, str):
            raise ConfigError(f"{where}: keys and values must be strings")
        result[key] = raw
    return result


def _parse_server(raw: Any, index: int) -> ServerConfig:
    where = f"servers[{index}]"
    raw = _require_type(raw, Mapping, where)
    unknown = sorted(set(raw) - _SERVER_KEYS)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {unknown}; allowed: {sorted(_SERVER_KEYS)}")

    name = _require_type(raw.get("name"), str, f"{where}.name")
    if NAME_RE.match(name) is None:
        raise ConfigError(
            f"{where}.name: {name!r} violates ^[a-z][a-z0-9_-]{{0,15}}$ "
            "(lowercase, starts with a letter, at most 16 chars)"
        )
    transport = _require_type(raw.get("transport"), str, f"{where}.transport")
    if transport not in TRANSPORTS:
        raise ConfigError(f"{where}.transport: must be one of {list(TRANSPORTS)}, got {transport!r}")

    command_raw = raw.get("command", [])
    if not isinstance(command_raw, list) or not all(isinstance(part, str) for part in command_raw):
        raise ConfigError(f"{where}.command: must be an array of strings")
    command = tuple(command_raw)
    cwd = raw.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ConfigError(f"{where}.cwd: must be a string")
    url = raw.get("url")
    if url is not None and not isinstance(url, str):
        raise ConfigError(f"{where}.url: must be a string")

    headers_env = _mapping_of_strings(raw.get("headers_env", {}), f"{where}.headers_env")
    for header, env_name in headers_env.items():
        if HEADER_NAME_RE.match(header) is None:
            raise ConfigError(f"{where}.headers_env: invalid HTTP header name {header!r}")
        if ENV_NAME_RE.match(env_name) is None:
            raise ConfigError(f"{where}.headers_env[{header!r}]: {env_name!r} is not an env var name")
    env_from = _mapping_of_strings(raw.get("env_from", {}), f"{where}.env_from")
    for child_name, env_name in env_from.items():
        if ENV_NAME_RE.match(child_name) is None:
            raise ConfigError(f"{where}.env_from: invalid child env var name {child_name!r}")
        if ENV_NAME_RE.match(env_name) is None:
            raise ConfigError(f"{where}.env_from[{child_name!r}]: {env_name!r} is not an env var name")

    if transport == "stdio":
        if not command:
            raise ConfigError(f"{where}.command: stdio transport requires a non-empty command array")
        if url is not None:
            raise ConfigError(f"{where}.url: not allowed with transport = \"stdio\"")
        if headers_env:
            raise ConfigError(f"{where}.headers_env: only valid with transport = \"http\"; use env_from for stdio")
    else:
        if not url:
            raise ConfigError(f"{where}.url: http transport requires an http(s) URL")
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConfigError(f"{where}.url: must be an absolute http(s) URL")
        if parsed.username or parsed.password:
            raise ConfigError(f"{where}.url: credentials in the URL are forbidden; use headers_env")
        if command:
            raise ConfigError(f"{where}.command: not allowed with transport = \"http\"")
        if env_from:
            raise ConfigError(f"{where}.env_from: only valid with transport = \"stdio\"; use headers_env for http")

    risk_default = raw.get("risk_default", "high")
    if risk_default not in RISKS:
        raise ConfigError(f"{where}.risk_default: must be one of {list(RISKS)}, got {risk_default!r}")
    tool_risk = _mapping_of_strings(raw.get("tool_risk", {}), f"{where}.tool_risk")
    for tool, risk in tool_risk.items():
        if risk not in RISKS:
            raise ConfigError(
                f"{where}.tool_risk[{tool!r}]: must be one of {list(RISKS)}, got {risk!r}"
            )

    timeout_ms = raw.get("timeout_ms", 30_000)
    if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not (100 <= timeout_ms <= 600_000):
        raise ConfigError(f"{where}.timeout_ms: integer within [100, 600000] required")
    connect_timeout_ms = raw.get("connect_timeout_ms", 10_000)
    if (
        not isinstance(connect_timeout_ms, int)
        or isinstance(connect_timeout_ms, bool)
        or not (100 <= connect_timeout_ms <= 60_000)
    ):
        raise ConfigError(f"{where}.connect_timeout_ms: integer within [100, 60000] required")
    critical = raw.get("critical", False)
    if not isinstance(critical, bool):
        raise ConfigError(f"{where}.critical: must be a boolean")

    return ServerConfig(
        name=name,
        transport=transport,
        command=command,
        cwd=cwd,
        url=url,
        headers_env=headers_env,
        env_from=env_from,
        risk_default=risk_default,
        tool_risk=tool_risk,
        timeout_ms=timeout_ms,
        connect_timeout_ms=connect_timeout_ms,
        critical=critical,
    )


def parse_config(raw: Mapping[str, Any], *, source: Path | None = None) -> BridgeConfig:
    if not isinstance(raw, Mapping):
        raise ConfigError("config root must be a TOML table")
    unknown_top = sorted(set(raw) - {"bridge", "servers"})
    if unknown_top:
        raise ConfigError(f"unknown top-level key(s) {unknown_top}; allowed: ['bridge', 'servers']")

    bridge = raw.get("bridge", {})
    bridge = _require_type(bridge, Mapping, "bridge")
    unknown_bridge = sorted(set(bridge) - _BRIDGE_KEYS)
    if unknown_bridge:
        raise ConfigError(f"bridge: unknown key(s) {unknown_bridge}; allowed: {sorted(_BRIDGE_KEYS)}")

    health_page = _require_type(bridge.get("health_page", False), bool, "bridge.health_page")
    split_instances = bridge.get("split_instances", True)
    if not isinstance(split_instances, bool):
        raise ConfigError("bridge.split_instances: must be a boolean")
    instance_prefix = bridge.get("instance_prefix", "mcp-bridge")
    if not isinstance(instance_prefix, str) or PREFIX_RE.match(instance_prefix) is None:
        raise ConfigError("bridge.instance_prefix: lowercase letters/digits/hyphens, starting with a letter")
    max_tools = bridge.get("max_tools", 64)
    if not isinstance(max_tools, int) or isinstance(max_tools, bool) or not (1 <= max_tools <= 64):
        raise ConfigError("bridge.max_tools: integer within [1, 64] required (C-03 hard limit is 64)")
    max_timeout_ms = bridge.get("max_timeout_ms", 600_000)
    if (
        not isinstance(max_timeout_ms, int)
        or isinstance(max_timeout_ms, bool)
        or not (100 <= max_timeout_ms <= 600_000)
    ):
        raise ConfigError("bridge.max_timeout_ms: integer within [100, 600000] required")
    poll_interval_s = bridge.get("poll_interval_s", 300.0)
    if not isinstance(poll_interval_s, (int, float)) or isinstance(poll_interval_s, bool) or poll_interval_s <= 0:
        raise ConfigError("bridge.poll_interval_s: positive number required")
    retry_interval_s = bridge.get("retry_interval_s", 30.0)
    if not isinstance(retry_interval_s, (int, float)) or isinstance(retry_interval_s, bool) or retry_interval_s <= 0:
        raise ConfigError("bridge.retry_interval_s: positive number required")

    servers_raw = raw.get("servers", [])
    if not isinstance(servers_raw, list):
        raise ConfigError("servers: must be an array of tables ([[servers]])")
    servers = tuple(_parse_server(item, index) for index, item in enumerate(servers_raw))
    if not servers:
        raise ConfigError("servers: at least one upstream is required")
    names = [server.name for server in servers]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ConfigError(f"servers: duplicate name(s) {duplicates}")

    # Instance ids must be unique across ALL configured upstreams, even when a
    # process only runs one of them: otherwise `my_kb` and `my-kb` would fight
    # over `mcp-bridge-my-kb` in the topology depending on start order.
    by_instance: dict[str, str] = {}
    for server in servers:
        instance = instance_id_for(instance_prefix, server.name)
        if INSTANCE_RE.match(instance) is None:
            raise ConfigError(
                f"servers[{server.name!r}]: derived instance_id {instance!r} violates "
                "^[a-z0-9][a-z0-9-]{0,31}$ (prefix too long?)"
            )
        if instance in by_instance:
            raise ConfigError(
                f"servers: {by_instance[instance]!r} and {server.name!r} both derive instance_id "
                f"{instance!r}; rename one upstream (refusing to silently disambiguate)"
            )
        by_instance[instance] = server.name

    aggregate_id = f"{instance_prefix}-all"
    if INSTANCE_RE.match(aggregate_id) is None:
        raise ConfigError(f"bridge.instance_prefix: derived aggregate instance_id {aggregate_id!r} is invalid")

    return BridgeConfig(
        servers=servers,
        split_instances=split_instances,
        instance_prefix=instance_prefix,
        max_tools=max_tools,
        max_timeout_ms=max_timeout_ms,
        poll_interval_s=float(poll_interval_s),
        retry_interval_s=float(retry_interval_s),
        health_page=health_page,
        source=source,
    )


def load_config_file(path: str | Path) -> BridgeConfig:
    target = Path(path)
    try:
        with target.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {target}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {target}: {exc.strerror or exc}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{target}: invalid TOML: {exc}") from None
    try:
        return parse_config(raw, source=target)
    except ConfigError as exc:
        raise ConfigError(f"{target}: {exc}") from None


def load_config(
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    required: bool = True,
) -> BridgeConfig | None:
    """Load `BRIDGE_CONFIG`, else `./bridge.toml`, else nothing.

    `required=False` is used by `--print-manifest` / `--check`: those commands
    must work in a build container with no upstream config at all.
    """
    env = os.environ if env is None else env
    selected = path or env.get("BRIDGE_CONFIG") or None
    if selected is None:
        default = Path(DEFAULT_CONFIG_PATH)
        if not default.is_file():
            if required:
                raise ConfigError(
                    "no config: set BRIDGE_CONFIG=/path/bridge.toml or create ./bridge.toml "
                    "(see config.example.toml)"
                )
            return None
        selected = default
    return load_config_file(selected)


def resolve_instance(
    config: BridgeConfig,
    selector: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> InstancePlan:
    """Decide which upstreams this process serves and under which instance id."""
    env = os.environ if env is None else env
    if selector is None:
        selector = env.get("BRIDGE_UPSTREAM") or None
    selector = selector.strip() if isinstance(selector, str) else selector

    if not config.split_instances:
        if selector not in (None, "", "all"):
            raise ConfigError(
                f"BRIDGE_UPSTREAM={selector!r} conflicts with bridge.split_instances=false; "
                "either enable split_instances or use BRIDGE_UPSTREAM=all"
            )
        return InstancePlan(
            instance_id=f"{config.instance_prefix}-all",
            servers=config.servers,
            mode="aggregate",
            selector="all",
        )

    if selector in (None, ""):
        if len(config.servers) == 1:
            server = config.servers[0]
            return InstancePlan(
                instance_id=instance_id_for(config.instance_prefix, server.name),
                servers=(server,),
                mode="split",
                selector=server.name,
            )
        names = ", ".join(server.name for server in config.servers)
        raise ConfigError(
            "bridge.split_instances=true with more than one upstream: set "
            f"BRIDGE_UPSTREAM to one of [{names}] or 'all' (one upstream per process, D39)"
        )

    if selector == "all":
        return InstancePlan(
            instance_id=f"{config.instance_prefix}-all",
            servers=config.servers,
            mode="aggregate",
            selector="all",
        )

    server = config.server(str(selector))
    if server is None:
        names = ", ".join(item.name for item in config.servers)
        raise ConfigError(f"BRIDGE_UPSTREAM={selector!r} is not a configured upstream; known: [{names}]")
    return InstancePlan(
        instance_id=instance_id_for(config.instance_prefix, server.name),
        servers=(server,),
        mode="split",
        selector=server.name,
    )


def secret_values(config: BridgeConfig, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Current values of every env var the config references (for redaction).

    Called right before logging/connecting. Values are never stored on the
    config object, so `repr(config)`, a traceback or a dumped manifest cannot
    contain them.
    """
    env = os.environ if env is None else env
    values: list[str] = []
    for server in config.servers:
        for env_name in list(server.headers_env.values()) + list(server.env_from.values()):
            value = env.get(env_name)
            if value:
                values.append(value)
    return tuple(sorted(set(values), key=len, reverse=True))
