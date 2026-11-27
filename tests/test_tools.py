"""Pure-logic tests: names, risk, schemas, result conversion, errors, redaction.

No SDK, no subprocess, no socket. These are the rules a reviewer can check
against M5 §五/§六 without trusting any integration.
"""

from __future__ import annotations

import ast
import base64
import json
from pathlib import Path

import pytest

from mcp_bridge import tools


def test_tools_module_does_not_import_the_sdk():
    tree = ast.parse(Path(tools.__file__).read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name == "vade_sdk" or name.startswith("vade_sdk.")]
    assert not [name for name in imported if name == "vade" or name.startswith("vade.")]


def test_mangle_handles_delete_all_and_punctuation():
    assert tools.mangle("fake", "delete-all") == "s_fake_delete_all"
    assert tools.mangle("fake", "Delete.All") == "s_fake_delete_all"
    assert tools.mangle("fake", "a/b c") == "s_fake_a_b_c"
    assert tools.mangle("my-kb", "read") == "s_my_kb_read"


def test_mangle_is_always_a_valid_tool_name_and_respects_64_chars():
    name = tools.mangle("srv", "x" * 200)
    assert len(name) <= tools.MAX_TOOL_NAME
    assert name.startswith("s_srv_")
    assert name == name.rstrip("_")
    import re

    assert re.match(r"^[a-z][a-z0-9_]{0,63}$", name)


def test_plan_names_resolves_sanitization_collisions_deterministically():
    plan = tools.plan_names([("fake", "same-tool"), ("fake", "same.tool"), ("fake", "same_tool")])
    names = [proxy for _, _, proxy in plan.assigned]
    assert names == ["s_fake_same_tool", "s_fake_same_tool_2", "s_fake_same_tool_3"]
    assert not plan.skipped
    # Same input in a different order => same assignment.
    again = tools.plan_names([("fake", "same_tool"), ("fake", "same-tool"), ("fake", "same.tool")])
    assert again == plan


def test_plan_names_collides_across_servers_when_prefixes_concatenate():
    # ("a_b", "c") and ("a", "b_c") both sanitize to s_a_b_c.
    plan = tools.plan_names([("a_b", "c"), ("a", "b_c")])
    names = sorted(proxy for _, _, proxy in plan.assigned)
    assert names == ["s_a_b_c", "s_a_b_c_2"]


def test_plan_names_truncates_by_upstream_then_tool_and_reports_it():
    pairs = [(f"srv{index:02d}", "x") for index in range(70)]
    plan = tools.plan_names(pairs, limit=64)
    assert len(plan.assigned) == 64
    assert len(plan.truncated) == 6
    assert plan.truncated[0][0] == "srv64"
    assert plan.assigned[0][0] == "srv00"


def test_risk_explicit_wins_readonly_maps_low_and_absence_maps_high():
    assert tools.resolve_risk("medium", {"destructiveHint": True}, "high") == "medium"
    assert tools.resolve_risk(None, {"readOnlyHint": True}, "high") == "low"
    assert tools.resolve_risk(None, {"destructiveHint": True, "readOnlyHint": True}, "low") == "high"
    assert tools.resolve_risk(None, None, "high") == "high"
    assert tools.resolve_risk(None, {}, "high") == "high"


def test_risk_ignores_string_annotations():
    # A sloppy server sending "true" must not downgrade a tool.
    assert tools.resolve_risk(None, {"readOnlyHint": "true"}, "high") == "high"


def test_risk_rejects_unknown_values():
    with pytest.raises(ValueError):
        tools.resolve_risk("critical", None, "high")
    with pytest.raises(ValueError):
        tools.resolve_risk(None, None, "none")


def test_idempotent_is_false_unless_the_upstream_declares_it():
    assert tools.resolve_idempotent(None) is False
    assert tools.resolve_idempotent({}) is False
    assert tools.resolve_idempotent({"idempotentHint": True}) is True
    assert tools.resolve_idempotent({"readOnlyHint": True}) is True


def test_schema_is_preserved_verbatim_when_valid():
    raw = {
        "type": "object",
        "properties": {"q": {"type": "string", "enum": ["a", "b"]}},
        "required": ["q"],
        "additionalProperties": False,
        "description": "search",
    }
    schema, warnings = tools.sanitize_input_schema(raw)
    assert schema == raw
    assert warnings == []
    assert schema is not raw  # deep copy: upstream cannot mutate the manifest


def test_schema_drops_required_entries_without_properties():
    schema, warnings = tools.sanitize_input_schema(
        {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a", "missing"]}
    )
    assert schema["required"] == ["a"]
    assert any("missing" in warning for warning in warnings)


def test_schema_degrades_non_object_roots_and_oversized_schemas():
    schema, warnings = tools.sanitize_input_schema({"type": "string"})
    assert schema["type"] == "object" and schema["additionalProperties"] is True
    assert warnings

    huge = {
        "type": "object",
        "properties": {f"p{index}": {"type": "string", "description": "x" * 100} for index in range(400)},
    }
    schema, warnings = tools.sanitize_input_schema(huge)
    assert schema["properties"] == {}
    assert any("bytes" in warning for warning in warnings)


def test_description_is_non_blank_and_capped():
    assert tools.clean_description(None, "kb", "recall") == "MCP tool kb/recall"
    assert len(tools.clean_description("x" * 900, "kb", "recall")) <= 512


def test_convert_text_and_image_metadata_without_base64():
    encoded = base64.b64encode(b"\x89PNG" + b"x" * 1000).decode("ascii")
    result = tools.convert_call_result(
        {
            "content": [
                {"type": "text", "text": "first"},
                {"type": "text", "text": "second"},
                {"type": "image", "mimeType": "image/png", "data": encoded},
            ],
            "isError": False,
        }
    )
    assert result["text"] == "first\nsecond"
    assert result["parts"] == [{"type": "image", "mime": "image/png", "size": 1004}]
    assert "data" not in json.dumps(result)
    assert encoded[:32] not in json.dumps(result)
    assert result["truncated"] is False


def test_convert_embedded_resource_returns_metadata_not_body():
    result = tools.convert_call_result(
        {
            "content": [
                {
                    "type": "resource",
                    "resource": {
                        "uri": "file:///notes.txt",
                        "mimeType": "text/plain",
                        "text": "TOP-SECRET-RESOURCE-BODY",
                    },
                },
                {
                    "type": "resource",
                    "resource": {"uri": "file:///blob.bin", "blob": base64.b64encode(b"z" * 512).decode()},
                },
            ]
        }
    )
    serialized = json.dumps(result)
    assert "TOP-SECRET-RESOURCE-BODY" not in serialized
    assert result["parts"][0] == {
        "type": "resource",
        "uri": "file:///notes.txt",
        "mime": "text/plain",
        "size": len("TOP-SECRET-RESOURCE-BODY"),
    }
    assert result["parts"][1]["size"] == 512


def test_convert_caps_oversized_text_and_marks_truncated():
    result = tools.convert_call_result(
        {"content": [{"type": "text", "text": "é" * 1_200_000}]}, max_bytes=2 * 1024 * 1024
    )
    assert result["truncated"] is True
    assert len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= 2 * 1024 * 1024
    assert "\ufffd" not in result["text"]  # UTF-8 boundary, no replacement chars


def test_convert_caps_many_metadata_entries():
    content = [{"type": "image", "mimeType": "image/png", "data": "AAAA"} for _ in range(5000)]
    result = tools.convert_call_result({"content": content}, max_bytes=20_000)
    assert result["truncated"] is True
    assert len(result["parts"]) < 5000
    assert len(json.dumps(result).encode("utf-8")) <= 20_000


def test_convert_is_error_flag_survives():
    assert tools.convert_call_result({"content": [], "isError": True})["is_error"] is True


def test_map_rpc_error_uses_c04_codes():
    assert tools.map_rpc_error(-32601, "no")[0] == "NOT_FOUND"
    assert tools.map_rpc_error(-32602, "bad")[0] == "INVALID_ARGUMENT"
    assert tools.map_rpc_error(-32603, "boom")[0] == "INTERNAL"
    assert tools.map_rpc_error(-32042, "server")[0] == "UNAVAILABLE"
    assert tools.map_rpc_error(12345, "weird")[0] == "INTERNAL"


def test_error_messages_are_one_line_and_bounded():
    code, message = tools.map_rpc_error(-32603, "line1\nline2\t" + "x" * 1000)
    assert code == "INTERNAL"
    assert "\n" not in message and "\t" not in message
    assert len(message) <= 300


def test_map_http_status():
    assert tools.map_http_status(401)[0] == "AUTH_FAILED"
    assert tools.map_http_status(403)[0] == "PERMISSION_DENIED"
    assert tools.map_http_status(404)[0] == "NOT_FOUND"
    assert tools.map_http_status(429)[0] == "OVERLOADED"
    assert tools.map_http_status(503)[0] == "UNAVAILABLE"
    assert tools.map_http_status(418)[0] == "INVALID_ARGUMENT"


def test_redact_hides_longest_secret_and_handles_substrings():
    text = "token=abc123 and full=abc123456"
    assert tools.redact(text, ["abc123", "abc123456"]) == "token=*** and full=***"
