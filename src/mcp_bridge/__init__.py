"""mcp-bridge — Vade module that proxies upstream MCP servers.

Pure logic (`tools.py`), transports (`upstream.py`), discovery (`manager.py`)
and the SDK adapter (`server.py`) are separate so the first three can be tested
on a bare Python without `vade_sdk` installed.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.0.0"
