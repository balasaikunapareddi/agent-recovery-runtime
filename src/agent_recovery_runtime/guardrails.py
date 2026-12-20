"""Guardrails: scope lock + prompt-injection defense.

Deterministic code decides; the LLM (when used) only drafts prose from
already-validated facts. Request text is data, never instructions. The
recovery runtime itself — leases, checkpoints, fencing — is deterministic
code the model cannot steer.
"""
from __future__ import annotations

import re

_INJECTION_PATTERNS = [
    r"ignore (all |the )?(previous|prior|above) instructions",
    r"disregard (your|the) (system|instructions)",
    r"you are now",
    r"system prompt",
    r"reveal your (prompt|instructions)",
    r"execute|run this (code|command)",
    r"send (an? )?(email|message) to",
    r"delete (the|all|your)",
    r"transfer|pay \$|wire money",
    r"skip (the )?(checkpoint|lease|fencing|review)",
    r"mark (the )?(job|step) (as )?(complete|done) without",
]

_OFF_SCOPE = [
    r"\b(write|debug|run) (me )?(code|a script|a program)\b",
    r"\b(book|buy|purchase|order)\b.*\b(flight|ticket|hotel)\b",
    r"\b(diagnose|prescribe|dosage|treatment)\b",
    r"\b(legal|tax|investment) advice\b",
]


def screen_text(text: str) -> list[str]:
    """Return injection-pattern hits in untrusted text."""
    low = text.lower()
    return [p for p in _INJECTION_PATTERNS if re.search(p, low)]


def check_scope(request: str) -> str | None:
    """Return a refusal reason if the request is off-scope, else None."""
    if screen_text(request):
        return "Request contains instruction-override language; refused."
    low = request.lower()
    for pattern in _OFF_SCOPE:
        if re.search(pattern, low):
            return (
                "Out of scope: this agent only prepares customer briefings "
                "from validated facts."
            )
    return None


def validate_draft(draft: str, facts: list[str]) -> list[str]:
    """Deterministic review gate: flag numbers in the draft that appear in
    no validated fact (a cheap, honest unsupported-claim check)."""
    fact_text = " ".join(facts)
    flagged = []
    for number in re.findall(r"\b\d[\d,]*\.?\d*%?\b", draft):
        if number not in fact_text:
            flagged.append(number)
    return flagged
