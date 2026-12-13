"""Optional C-19 status snapshot. No probes, tools, actions or routing changes."""

from __future__ import annotations

import time
from typing import Any, Mapping

from .manager import BridgeManager

_PAGE_ID = "bridge_health"
_LABELS = {"ok": "正常", "degraded": "降级", "offline": "离线", "unknown": "待确认"}


def health_page() -> dict[str, Any]:
    return {
        "id": _PAGE_ID,
        "title": "上游健康（自报）",
        "icon": "chart",
        "version": 1,
        "schema": {
            "type": "column",
            "props": {"gap": "m"},
            "children": [
                {"type": "text", "data_ref": "page.state.health", "props": {"style": "title"}},
                {
                    "type": "row",
                    "props": {"gap": "s", "wrap": True},
                    "children": [
                        {"type": "text", "props": {"text": "已连接", "max_lines": 2}},
                        {"type": "text", "data_ref": "page.state.connected", "props": {"format": "int"}},
                    ],
                },
                {
                    "type": "row",
                    "props": {"gap": "s", "wrap": True},
                    "children": [
                        {"type": "text", "props": {"text": "上游总数", "max_lines": 2}},
                        {"type": "text", "data_ref": "page.state.total", "props": {"format": "int"}},
                    ],
                },
                {
                    "type": "text",
                    "props": {"text": "不是 Core 连接状态。", "style": "caption", "max_lines": 2},
                },
                {
                    "type": "text",
                    "props": {"text": "上游快照可能有缓存。", "style": "caption", "max_lines": 2},
                },
            ],
        },
    }


class HealthStateReader:
    """One synchronous, instance-local reader; discard all raw diagnostic fields."""

    def __init__(self, manager: BridgeManager) -> None:
        self._manager = manager
        self._previous: tuple[str, int, int] | None = None
        self._rev = 0

    def __call__(self, params: Mapping[str, Any]) -> dict[str, Any]:
        from vade_sdk import ToolError

        page = params.get("page_id")
        if set(params) != {"page_id"} or not isinstance(page, str) or not page:
            raise ToolError("INVALID_ARGUMENT", "expected only page_id")
        if page != _PAGE_ID:
            raise ToolError("NOT_FOUND", "no such page")

        try:
            local = self._manager.status()
            rows = local["upstreams"].values()
            health = _LABELS.get(local["state"], _LABELS["unknown"])
            connected = sum(row["connected"] is True for row in rows)
            total = len(rows)
        except Exception:
            # The SDK returns exception messages over RPC; never forward them.
            raise ToolError("UNSUPPORTED", "health snapshot unavailable") from None

        view = health, connected, total
        if view != self._previous:
            # Wall-clock microseconds normally outlive a process restart and
            # fit JSON's safe integer range. Preserve order on clock rollback
            # within this process; unchanged observations share a revision.
            self._rev = max(self._rev + 1, time.time_ns() // 1_000)
            self._previous = view
        return {"rev": self._rev, "state": {"health": health, "connected": connected, "total": total}}
