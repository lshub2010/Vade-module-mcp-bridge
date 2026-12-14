"""Pure bridge logic: name mangling, risk policy, schema clean-up, result conversion.

This module is deliberately SDK-free and side-effect-free. Every rule that can
be tested without a subprocess, a socket or a Vade connection lives here: M5's
hard requirements (unknown risk is HIGH, no inline base64, 2 MB cap, name
collisions never silently overwrite) are all decided by these functions.

No `vade_sdk` import — enforced by an AST test.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "MAX_TOOL_NAME",
    "MAX_DESCRIPTION_LEN",
    "MAX_RESULT_BYTES",
    "MAX_WIRE_RESULT_BYTES",
    "MAX_SCHEMA_BYTES",
    "RISKS",
    "SkippedTool",
    "NamePlan",
    "mangle",
    "plan_names",
    "resolve_risk",
    "resolve_idempotent",
    "clean_description",
    "sanitize_input_schema",
    "convert_call_result",
    "map_rpc_error",
    "map_http_status",
    "redact",
    "sanitize_message",
]

MAX_TOOL_NAME = 64
MAX_DESCRIPTION_LEN = 512
MAX_RESULT_BYTES = 2 * 1024 * 1024
# The M5 ceiling is not a C-01 frame budget. Leave space for RPC metadata
# and match fs, shell, web and model on the protocol-facing path.
MAX_WIRE_RESULT_BYTES = 48 * 1024
MAX_SCHEMA_BYTES = 16 * 1024
MAX_MESSAGE_LEN = 300
RISKS = ("low", "medium", "high")

_UNSAFE = re.compile(r"[^a-z0-9_]")
_PERMISSIVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": True,
}


# --------------------------------------------------------------------- naming
def _clean(value: str) -> str:
    return _UNSAFE.sub("_", str(value).lower())


def mangle(server: str, tool: str) -> str:
    """Map an upstream tool name onto the LLM-safe `s_<server>_<tool>` space.

    LLM-facing names only allow ``[a-z0-9_]``; upstream names may contain ``-``,
    ``.``, ``/`` or mixed case. The server segment is cleaned too: config allows
    ``-`` in an upstream alias (needed for the ``my_kb`` vs ``my-kb`` instance
    collision rule), and a raw ``-`` would make the tool name invalid anyway.
    """
    name = f"s_{_clean(server)}_{_clean(tool)}"[:MAX_TOOL_NAME].rstrip("_")
    return name


@dataclass(frozen=True)
class SkippedTool:
    server: str
    tool: str
    reason: str


@dataclass(frozen=True)
class NamePlan:
    #: (server, upstream tool name, proxy name), sorted and capped.
    assigned: tuple[tuple[str, str, str], ...]
    #: Tools dropped because no unique 64-char name could be produced.
    skipped: tuple[SkippedTool, ...]
    #: Tools dropped by the per-instance limit (sorted by upstream name).
    truncated: tuple[tuple[str, str], ...]


def _suffixed(base: str, n: int) -> str:
    if n <= 1:
        return base
    suffix = f"_{n}"
    return (base[: MAX_TOOL_NAME - len(suffix)] + suffix).rstrip("_")


def plan_names(pairs: Iterable[tuple[str, str]], limit: int = 64) -> NamePlan:
    """Assign unique proxy names, deterministically.

    Sorting by ``(server, tool)`` makes the result independent of upstream
    response order: the same config yields the same names and the same
    truncation set on every start. Collisions (two upstream names that sanitize
    to the same string, or a truncated prefix) get ``_2``, ``_3`` …; if 100
    candidates are all taken the tool is skipped with a warning, never silently
    mapped onto somebody else's name.
    """
    ordered: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for server, tool in pairs:
        key = (str(server), str(tool))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        ordered.append(key)
    ordered.sort(key=lambda item: (item[0], item[1]))

    taken: set[str] = set()
    assigned: list[tuple[str, str, str]] = []
    skipped: list[SkippedTool] = []
    truncated: list[tuple[str, str]] = []
    full = False

    for server, tool in ordered:
        if full:
            truncated.append((server, tool))
            continue
        base = mangle(server, tool)
        chosen: str | None = None
        for attempt in range(1, 101):
            candidate = _suffixed(base, attempt)
            if candidate not in taken:
                chosen = candidate
                break
        if chosen is None:
            skipped.append(SkippedTool(server, tool, f"no unique name for {base!r} after 100 attempts"))
            continue
        taken.add(chosen)
        assigned.append((server, tool, chosen))
        if len(assigned) >= limit:
            full = True

    return NamePlan(tuple(assigned), tuple(skipped), tuple(truncated))


# ----------------------------------------------------------------------- risk
def resolve_risk(
    explicit: str | None,
    annotations: Mapping[str, Any] | None,
    risk_default: str = "high",
) -> str:
    """Explicit config > trustworthy upstream annotation > default.

    Absence of a risk declaration is **high**, never low. Only boolean ``True``
    counts as an annotation: a string ``"true"`` from a sloppy server is
    ignored, because trusting it could silently downgrade a delete to low.
    """
    if explicit is not None:
        if explicit not in RISKS:
            raise ValueError(f"risk must be one of {list(RISKS)}, got {explicit!r}")
        return explicit
    if risk_default not in RISKS:
        raise ValueError(f"risk_default must be one of {list(RISKS)}, got {risk_default!r}")
    if isinstance(annotations, Mapping):
        if annotations.get("destructiveHint") is True:
            return "high"
        if annotations.get("readOnlyHint") is True:
            return "low"
    return risk_default


def resolve_idempotent(annotations: Mapping[str, Any] | None) -> bool:
    """Conservative: an undeclared tool is NOT idempotent."""
    if isinstance(annotations, Mapping):
        if annotations.get("readOnlyHint") is True:
            return True
        if annotations.get("idempotentHint") is True:
            return True
    return False


# ------------------------------------------------------------------ metadata
def clean_description(raw: Any, server: str, tool: str) -> str:
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        text = f"MCP tool {server}/{tool}"
    if len(text) > MAX_DESCRIPTION_LEN:
        text = text[: MAX_DESCRIPTION_LEN - 1].rstrip() + "…"
    return text


def sanitize_input_schema(
    raw: Any, *, max_bytes: int = MAX_SCHEMA_BYTES
) -> tuple[dict[str, Any], list[str]]:
    """Return a core-acceptable object schema plus human warnings.

    The upstream schema is preserved as-is where possible (nested objects,
    enums, defaults, descriptions). Only what C-03 would reject is repaired:
    a non-object root, a non-object ``properties``, and ``required`` entries
    that name no declared property. Anything too large to fit comfortably in
    one manifest frame degrades to a permissive object schema — a bridge whose
    registration is rejected because one upstream shipped a 100 KB schema would
    lose *every* tool from that upstream.
    """
    warnings: list[str] = []
    if not isinstance(raw, Mapping):
        return copy.deepcopy(_PERMISSIVE_SCHEMA), [
            "inputSchema is missing or not an object; using a permissive object schema"
        ]
    try:
        schema: dict[str, Any] = copy.deepcopy(dict(raw))
    except Exception:
        return copy.deepcopy(_PERMISSIVE_SCHEMA), ["inputSchema is not copyable; using a permissive object schema"]

    root_type = schema.get("type")
    if root_type is None:
        schema["type"] = "object"
        warnings.append("inputSchema.type was missing; assumed 'object'")
    elif root_type != "object":
        return copy.deepcopy(_PERMISSIVE_SCHEMA), [
            f"inputSchema.type is {root_type!r}, not 'object'; using a permissive object schema"
        ]

    properties = schema.get("properties")
    if properties is None:
        schema["properties"] = {}
    elif not isinstance(properties, Mapping):
        schema["properties"] = {}
        warnings.append("inputSchema.properties was not an object; ignored")
    else:
        schema["properties"] = dict(properties)

    required = schema.get("required")
    if required is not None:
        if not isinstance(required, list):
            schema["required"] = []
            warnings.append("inputSchema.required was not an array; ignored")
        else:
            kept: list[str] = []
            dropped: list[str] = []
            for name in required:
                if isinstance(name, str) and name in schema["properties"]:
                    kept.append(name)
                else:
                    dropped.append(repr(name))
            if dropped:
                warnings.append(
                    "inputSchema.required named undeclared properties, dropped: " + ", ".join(dropped[:5])
                )
            schema["required"] = kept

    try:
        encoded = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        return copy.deepcopy(_PERMISSIVE_SCHEMA), [
            f"inputSchema is not JSON-serialisable ({type(exc).__name__}); using a permissive object schema"
        ]
    if len(encoded.encode("utf-8")) > max_bytes:
        return copy.deepcopy(_PERMISSIVE_SCHEMA), [
            f"inputSchema is {len(encoded.encode('utf-8'))} bytes > {max_bytes}; using a permissive object schema"
        ]
    return schema, warnings


# ------------------------------------------------------------------- results
def _b64_decoded_size(data: Any) -> int:
    if not isinstance(data, str):
        return 0
    stripped = "".join(data.split())
    if not stripped:
        return 0
    padding = len(stripped) - len(stripped.rstrip("="))
    try:
        return max(0, len(stripped) * 3 // 4 - padding)
    except Exception:  # pragma: no cover - arithmetic cannot fail
        return 0


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def convert_call_result(result: Any, max_bytes: int = MAX_RESULT_BYTES) -> dict[str, Any]:
    """Convert MCP ``tools/call`` content[] into a small, JSON-safe result.

    Returned shape::

        {"text": "...", "parts": [{"type": "image", "mime": ..., "size": ...}],
         "is_error": false, "truncated": false}

    Image/audio bytes and embedded resources become **metadata only**. A
    resource's text/blob is never copied into the tool result: that is exactly
    the "context explosion" M5 forbids. ``size`` is the decoded byte size, so a
    caller can tell a 12-byte icon from a 4 MB screenshot without receiving it.
    """
    if max_bytes <= 0:
        max_bytes = MAX_RESULT_BYTES
    if not isinstance(result, Mapping):
        return {"text": "", "parts": [], "is_error": False, "truncated": True}

    content = result.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        content = []

    text_chunks: list[str] = []
    parts: list[dict[str, Any]] = []
    truncated = False

    for item in content:
        if not isinstance(item, Mapping):
            truncated = True
            continue
        kind = item.get("type")
        if kind == "text":
            value = item.get("text")
            if isinstance(value, str):
                text_chunks.append(value)
            elif value is not None:
                text_chunks.append(str(value))
        elif kind in ("image", "audio"):
            parts.append(
                {
                    "type": kind,
                    "mime": str(item.get("mimeType") or item.get("mime") or "application/octet-stream"),
                    "size": _b64_decoded_size(item.get("data")),
                }
            )
        elif kind == "resource":
            resource = item.get("resource")
            resource = resource if isinstance(resource, Mapping) else {}
            meta: dict[str, Any] = {
                "type": "resource",
                "uri": str(resource.get("uri") or ""),
                "mime": str(resource.get("mimeType") or resource.get("mime") or "application/octet-stream"),
            }
            if isinstance(resource.get("text"), str):
                meta["size"] = len(resource["text"].encode("utf-8"))
            elif "blob" in resource:
                meta["size"] = _b64_decoded_size(resource.get("blob"))
            else:
                meta["size"] = 0
            if resource.get("name"):
                meta["name"] = str(resource["name"])
            parts.append(meta)
        elif kind == "resource_link":
            parts.append(
                {
                    "type": "resource_link",
                    "uri": str(item.get("uri") or ""),
                    "mime": str(item.get("mimeType") or "application/octet-stream"),
                    "name": str(item.get("name") or ""),
                }
            )
        else:
            parts.append({"type": str(kind or "unknown")})

    text = "\n".join(text_chunks)
    output: dict[str, Any] = {
        "text": text,
        "parts": parts,
        "is_error": bool(result.get("isError")),
        "truncated": truncated,
    }

    # Metadata itself can be adversarial (thousands of content entries). Keep
    # at most half the budget for parts, then fit the text into the rest.
    parts_budget = max_bytes // 2
    kept_parts: list[dict[str, Any]] = []
    used = 0
    for part in parts:
        size = len(json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
        if used + size > parts_budget:
            truncated = True
            break
        kept_parts.append(part)
        used += size
    output["parts"] = kept_parts

    text_budget = max(0, max_bytes - used - 256)
    if len(text.encode("utf-8")) > text_budget:
        text = _truncate_utf8(text, text_budget)
        truncated = True
    output["text"] = text
    output["truncated"] = truncated

    # Escaped controls cost up to six JSON bytes per source character.
    # Subtracting their serialized overhead from raw UTF-8 can erase the
    # entire result. Instead keep a maximal, Unicode-safe text prefix.
    def encoded_size() -> int:
        return len(json.dumps(output, ensure_ascii=False).encode("utf-8"))

    if encoded_size() > max_bytes:
        output["truncated"] = True
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            output["text"] = text[:mid]
            if encoded_size() <= max_bytes:
                low = mid
            else:
                high = mid - 1
        output["text"] = text[:low]
    return output


# -------------------------------------------------------------------- errors
_RPC_CODES = {
    -32700: "INTERNAL",  # parse error: the upstream is broken, not the caller
    -32600: "INVALID_ARGUMENT",
    -32601: "NOT_FOUND",
    -32602: "INVALID_ARGUMENT",
    -32603: "INTERNAL",
}


def sanitize_message(text: Any, limit: int = MAX_MESSAGE_LEN) -> str:
    """One line, no traceback, bounded length. Never includes a stack."""
    value = str(text).replace("\r", " ").replace("\n", " ")
    value = " ".join(value.split())
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + "…"
    return value


def map_rpc_error(code: Any, message: Any = None, *, upstream: str = "upstream") -> tuple[str, str]:
    """Map a JSON-RPC error object onto a C-04 code + a bounded message."""
    vade = _RPC_CODES.get(code, "INTERNAL") if isinstance(code, int) else "INTERNAL"
    if isinstance(code, int) and -32099 <= code <= -32000:
        # MCP reserves this range for implementation-defined server errors.
        vade = "UNAVAILABLE"
    detail = sanitize_message(message) if message else ""
    text = f"{upstream}: JSON-RPC error {code!r}"
    if detail:
        text += f": {detail}"
    return vade, sanitize_message(text)


def map_http_status(status: int, *, upstream: str = "upstream") -> tuple[str, str]:
    if status == 400:
        code = "INVALID_ARGUMENT"
    elif status == 401:
        code = "AUTH_FAILED"
    elif status == 403:
        code = "PERMISSION_DENIED"
    elif status == 404:
        code = "NOT_FOUND"
    elif status == 408:
        code = "TIMEOUT"
    elif status == 413:
        code = "PAYLOAD_TOO_LARGE"
    elif status == 429:
        code = "OVERLOADED"
    elif 300 <= status <= 399:
        # Redirects are refused at the transport (Authorization must not be
        # replayed to another URL); surface it as retriable/unavailable.
        code = "UNAVAILABLE"
    elif 500 <= status <= 599:
        code = "UNAVAILABLE"
    elif 400 <= status <= 499:
        code = "INVALID_ARGUMENT"
    else:
        code = "INTERNAL"
    return code, sanitize_message(f"{upstream}: HTTP {status}")


# ------------------------------------------------------------------- redact
def redact(text: Any, secrets: Sequence[str] | Iterable[str]) -> str:
    """Replace every known secret value with ``***``.

    Longest first so a token that contains a shorter one is fully hidden. The
    function is used on log lines and on upstream error text — a server that
    echoes ``Authorization`` into its error message must not leak it into the
    module log.
    """
    output = str(text)
    unique = {str(secret) for secret in secrets if secret}
    for secret in sorted(unique, key=len, reverse=True):
        output = output.replace(secret, "***")
    return output
