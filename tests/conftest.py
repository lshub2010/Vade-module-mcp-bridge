"""Test path setup only. No fixtures that hide real subprocesses."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Local workspace layout: the SDK lives next to the module. Absent in CI,
# where the SDK-dependent tests skip themselves.
SDK = ROOT.parent / "Vade" / "sdk" / "python"
if SDK.is_dir():
    sys.path.insert(0, str(SDK))
