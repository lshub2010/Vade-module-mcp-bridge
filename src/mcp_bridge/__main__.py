"""`python -m mcp_bridge` — the only entry point."""

from __future__ import annotations

import os

from .server import _setup_only_app, main


def run_public_profile(raw: bytes) -> int:
    """Private D112 format-2 hook; no transport options or CLI fallback."""
    expected = b'{"format":1,"mode":"setup-only"}'
    if type(raw) is not bytes or raw not in (expected, expected + b"\n"):
        raise ValueError("unsupported bridge profile")
    if os.environ.get("VADE_INSTANCE_ID") != "main":
        raise ValueError("unsupported bridge setup instance")
    return _setup_only_app().run([])


if __name__ == "__main__":
    raise SystemExit(main())
