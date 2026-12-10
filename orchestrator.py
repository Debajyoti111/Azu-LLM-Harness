"""Thin shim so `python <repo>/orchestrator.py ...` keeps working (the OpenClaw skill calls it by path)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness.orchestrator import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
