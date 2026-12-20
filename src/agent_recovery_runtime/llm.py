"""Live LLM client (Gemini via REST, stdlib only) + honest offline fallback.

Set ``GEMINI_API_KEY`` (or ``GOOGLE_API_KEY``) and the drafting step calls
the real model — default ``gemini-3.5-flash-lite`` (override with
``RECOVERY_MODEL``). Without a key the step is deterministic and labeled
``offline-deterministic`` everywhere it surfaces; it never pretends to be
a live model.
"""
from __future__ import annotations

import json
import os
import urllib.request

DEFAULT_MODEL = "gemini-3.5-flash-lite"


class GeminiClient:
    """Minimal Gemini generateContent client. No SDK, no mocking."""

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL):
        self.api_key = api_key
        self.model = model
        self.mode = f"live:{model}"
        self.calls = 0

    def generate(self, system_prompt: str, user_text: str) -> str:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent"
        )
        body = json.dumps({
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": user_text}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 512},
        }).encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json",
                     "x-goog-api-key": self.api_key},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.load(resp)
        self.calls += 1
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()


class OfflineClient:
    """Deterministic extractive drafting. Honestly labeled, never a model."""

    model = "offline-deterministic"
    mode = "offline-deterministic"
    calls = 0

    def generate(self, system_prompt: str, user_text: str) -> str:
        facts = [
            line[2:].strip() for line in user_text.splitlines()
            if line.startswith("- ")
        ]
        return " ".join(facts) if facts else user_text.strip()


def make_client():
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if key:
        return GeminiClient(key, os.environ.get("RECOVERY_MODEL", DEFAULT_MODEL))
    return OfflineClient()
