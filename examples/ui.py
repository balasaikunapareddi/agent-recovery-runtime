#!/usr/bin/env python3
"""Live UI with a Kill Worker button: http://127.0.0.1:8766

    python3 examples/ui.py
    GEMINI_API_KEY=... python3 examples/ui.py   # step 3 = real model
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_recovery_runtime.ui import serve  # noqa: E402

if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "8766")))
