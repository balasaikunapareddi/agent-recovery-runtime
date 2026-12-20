"""The demo agent workflow: prepare a customer briefing in six steps.

Each step writes a record downstream (its side effect) and is checkpointed
before the next step starts. Step 3 is the expensive one — a live LLM
call. Checkpointing is what stops a crash at step 5 from re-buying the
LLM call at step 3, and idempotency keys are what stop a crash at step 5
from publishing the briefing twice.

The downstream record store is modeled by an append-only ledger file when
``ledger_path`` is given (benchmark + UI). It deduplicates by idempotency
key exactly the way a well-behaved downstream API does: send the same key
twice, the effect happens once. Send no key (the whole-job-retry
baseline), and every retry is a brand-new effect.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from .guardrails import check_scope, validate_draft
from .llm import make_client
from .prompts import DRAFT_SYSTEM_PROMPT
from .runtime import NonRetryableError, Step, StepContext
from .schemas import StepResult

STEP_NAMES = [
    "validate_request",
    "gather_facts",
    "llm_draft",
    "review_draft",
    "publish_briefing",
    "notify_customer",
]

STEP_DESCRIPTIONS = {
    "validate_request": "Guardrails: scope lock + injection screen",
    "gather_facts": "Collect the validated facts for the briefing",
    "llm_draft": "Live LLM writes the briefing (the expensive step)",
    "review_draft": "Deterministic unsupported-claim check",
    "publish_briefing": "Publish the briefing (side effect)",
    "notify_customer": "Notify the customer (side effect)",
}

DEFAULT_PAYLOAD = {
    "request": "Prepare a briefing for the Acme renewal meeting.",
    "customer": "Acme",
    "facts": [
        "Acme renewed for 12 months.",
        "Usage grew 18% quarter over quarter.",
        "Support resolved 42 tickets with a 96% satisfaction score.",
        "The renewal meeting is scheduled with the platform team.",
    ],
}

_ledger_lock = threading.Lock()


def ledger_record(path: str | Path, entry: dict) -> None:
    with _ledger_lock:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")


def ledger_apply_effect(path: str | Path, step_name: str,
                        idempotency_key: str | None) -> bool:
    """Apply a downstream effect. With an idempotency key the downstream
    store deduplicates; without one, every call is a new effect."""
    with _ledger_lock:
        if idempotency_key and Path(path).exists():
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                entry = json.loads(line)
                if (entry.get("type") == "effect"
                        and entry.get("key") == idempotency_key):
                    with open(path, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "type": "duplicate_suppressed",
                            "step": step_name, "key": idempotency_key,
                        }) + "\n")
                    return False
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "effect", "step": step_name,
                "key": idempotency_key,
            }) + "\n")
        return True


def build_steps(client=None, step_delay: float = 0.0,
                ledger_path: str | Path | None = None,
                idempotent_effects: bool = True) -> list[Step]:
    client = client or make_client()

    def wrap(name, fn):
        def run(ctx: StepContext) -> StepResult:
            if ledger_path:
                ledger_record(ledger_path, {
                    "type": "exec", "step": name, "worker": ctx.worker_id,
                    "attempt": ctx.attempt,
                })
            if step_delay:
                time.sleep(step_delay)
            output, effect = fn(ctx)
            if ledger_path and effect is not None:
                key = (f"{ctx.job_id}:{name}" if idempotent_effects else None)
                ledger_apply_effect(ledger_path, name, key)
            return StepResult(output=output, effect=effect)
        return Step(name=name, fn=run, description=STEP_DESCRIPTIONS[name])

    def validate(ctx: StepContext):
        request = str(ctx.payload.get("request", ""))
        refusal = check_scope(request)
        if refusal:
            raise NonRetryableError(refusal)
        return ({"request": request, "accepted": True},
                {"record": "request_validated"})

    def gather(ctx: StepContext):
        facts = list(ctx.payload.get("facts", []))
        if not facts:
            raise NonRetryableError("no validated facts supplied")
        return ({"customer": ctx.payload.get("customer", "customer"),
                 "facts": facts},
                {"record": "facts_gathered", "fact_count": len(facts)})

    def draft(ctx: StepContext):
        facts = ctx.outputs["gather_facts"]["facts"]
        customer = ctx.outputs["gather_facts"]["customer"]
        user_text = (
            f"Customer: {customer}\nValidated facts:\n"
            + "\n".join(f"- {fact}" for fact in facts)
            + "\nWrite the briefing now."
        )
        text = client.generate(DRAFT_SYSTEM_PROMPT, user_text)
        return ({"draft": text, "model": client.model, "mode": client.mode},
                {"record": "draft_written", "model": client.model})

    def review(ctx: StepContext):
        facts = ctx.outputs["gather_facts"]["facts"]
        text = ctx.outputs["llm_draft"]["draft"]
        flagged = validate_draft(text, facts)
        return ({"approved": not flagged, "flagged_numbers": flagged},
                {"record": "draft_reviewed", "approved": not flagged})

    def publish(ctx: StepContext):
        if not ctx.outputs["review_draft"]["approved"]:
            raise NonRetryableError(
                "draft flagged for unsupported claims; not publishing")
        return ({"published": True,
                 "briefing": ctx.outputs["llm_draft"]["draft"]},
                {"record": "briefing_published"})

    def notify(ctx: StepContext):
        customer = ctx.outputs["gather_facts"]["customer"]
        return ({"notified": customer},
                {"record": "customer_notified", "customer": customer})

    return [
        wrap("validate_request", validate),
        wrap("gather_facts", gather),
        wrap("llm_draft", draft),
        wrap("review_draft", review),
        wrap("publish_briefing", publish),
        wrap("notify_customer", notify),
    ]
