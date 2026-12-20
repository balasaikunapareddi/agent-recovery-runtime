#!/usr/bin/env python3
"""Kill a real worker mid-job and recover. Live LLM if GEMINI_API_KEY set.

    python3 examples/demo.py
    GEMINI_API_KEY=... python3 examples/demo.py   # step 3 = real model
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_recovery_runtime.cli import demo  # noqa: E402

if __name__ == "__main__":
    sys.exit(demo())
