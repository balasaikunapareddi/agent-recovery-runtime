# Agent Recovery Runtime

**I unplugged my AI halfway. What happened next?**

Your agent is six steps into a job. It already paid for the LLM call,
already published the briefing, and is about to notify the customer —
when the container gets killed, the deploy rolls, or someone unplugs
the machine. What happens next depends entirely on how you built it:

- If the job lived **in the worker's memory**, it's gone. Not failed —
  *gone*. Nobody even knows it existed.
- If the job lived in a **queue with whole-job retry**, it restarts
  from step 1: the LLM call is bought again, the briefing is published
  a second time, the customer gets notified twice.
- If the job is **checkpointed with leases and fencing tokens**, a new
  worker picks it up exactly where the dead one left off. Finished
  steps are skipped. Side effects happen once. The customer never
  notices.

This repo is a complete, runnable durable-execution runtime for AI
agents that does the third thing — pure Python, zero dependencies, with
a live UI where you press a **Kill Worker** button and watch a real
worker process get SIGKILLed mid-job and the job survive it.

![Same crash, three designs](assets/concept.png)

## Quickstart (one command, no API key)

```bash
git clone https://github.com/balasaikunapareddi/agent-recovery-runtime
cd agent-recovery-runtime
python3 examples/demo.py            # kill a real worker mid-job, recover it
python3 examples/ui.py              # UI with a Kill Worker button
python3 examples/build_your_app.py  # build your own durable workflow
python3 -m unittest discover -s tests -v
```

**Test it yourself in the UI** — open http://127.0.0.1:8766 after
`python3 examples/ui.py`. Press **Start job**, wait until the LLM step
is checkpointed, press **Kill Worker (SIGKILL)**, watch the lease
expire and the job turn *abandoned*, then press **Recover with new
worker** and watch it resume from the last checkpoint — steps 1–3 are
skipped, not repeated, and every side effect is applied exactly once.

![UI: killed worker, recovered job](assets/ui-screenshot.png)

**Live model in the UI/demo** (real LLM drafting, nothing mocked):

```bash
GEMINI_API_KEY=... python3 examples/ui.py
# model defaults to gemini-3.5-flash-lite; override with RECOVERY_MODEL
```

Without a key the drafting step is deterministic and labeled
`offline-deterministic` everywhere — it never pretends to be a live
model. With a key, step 3 calls the real model, and the checkpoint is
what stops a crash at step 5 from re-buying that call.

## First, the context (plain English)

**Durable execution** means a long-running job survives the process
running it. Agents need it more than ordinary programs do: their steps
are slow, expensive (LLM calls), and full of side effects (publishing,
charging, notifying) that must not happen twice.

| Approach | Job survives a crash? | Progress survives? | Side effects duplicated? |
|---|---|---|---|
| **In-memory** (job in the worker process) | No — lost forever | No | No (job just vanishes) |
| **Persistent queue + whole-job retry** | Yes | No — restarts at step 1 | **Yes** — every finished step re-runs |
| **Checkpointed lease recovery (this repo)** | Yes | Yes — resumes after last checkpoint | No — idempotency keys deduplicate |

Think of it as the difference between a courier who memorizes the
route, one who restarts the whole route after any interruption, and
one who writes down every delivery as it happens — so whoever takes
over knows exactly what is already done.

## The six ideas, in plain words

1. **Persistent ownership** — the job is written to a store *before*
   any worker touches it. Workers are disposable; the job is not.
2. **Leases** — a worker doesn't own a job forever, only until its
   lease expires. Ownership is borrowed, with a deadline.
3. **Heartbeats** — a live worker keeps extending its lease. A dead
   worker stops heartbeating, the lease lapses, and the job becomes
   **abandoned** — visibly ownerless and safe to take over.
4. **Checkpoints** — after each step, its output is committed before
   the next step starts. Recovery resumes *after* the last checkpoint,
   so finished work (including the paid LLM call) is never repeated.
5. **Fencing tokens** — every takeover increments a token. If the
   "dead" worker was actually just slow or partitioned and wakes up
   later (a *zombie*), its commits carry the old token and are
   rejected. Two workers can never both write to the same job.
6. **Retry limits + idempotent effects** — attempts are counted; a job
   that keeps failing is dead-lettered instead of looping forever.
   Every side effect carries a stable idempotency key (`job:step`), so
   even if a step *does* re-run, the downstream effect happens once.

![Architecture](assets/architecture.png)

## Fair benchmark — real processes, real SIGKILL

Same six-step workflow, three recovery designs. For each, a real worker
subprocess is killed with **SIGKILL** (no cleanup, no graceful
shutdown) at every step boundary — after step 1, 2, 3, 4, and 5 of 6,
while the next step is in flight — twice each, 10 trials per design.
Then recovery is attempted and we measure what actually happened.
Reproduce: `PYTHONPATH=src python3 -m agent_recovery_runtime.cli benchmark --reps 2`

| Strategy | Trials | Completed | Lost | Repeated steps | Duplicate effects | Avg recovery |
|---|---:|---:|---:|---:|---:|---:|
| In-memory (no persistence) | 10 | **0** | **10** | 0 | 0 | never |
| Persistent queue, whole-job retry | 10 | 10 | 0 | 40 | 30 | 1.81s |
| **Checkpointed lease recovery (this runtime)** | 10 | **10** | **0** | 10 | **0** | **1.39s** |

How to read this honestly:

- **In-memory loses every job.** Zero repeated steps looks clean only
  because nothing survived to repeat.
- **Whole-job retry completes everything but duplicates 30 side
  effects** — the briefing published twice, the customer notified
  twice, the LLM step re-bought — and repeats 40 step executions.
  The later the crash, the worse it gets (killed after step 5: 5
  duplicate effects in one trial).
- **Checkpointed recovery completes everything with 0 duplicates.**
  Its 10 repeated steps are exactly one per trial: the step that was
  *in flight* when the kill landed. That step's effect had not been
  applied yet, so re-running it is correct, not wasteful — and if the
  effect *had* landed just before the kill, the idempotency key would
  suppress the duplicate.
- Recovery time includes waiting for the dead worker's lease to
  expire (0.8s in the benchmark). Shorter leases recover faster but
  risk taking over from a merely slow worker — fencing tokens are
  what make that takeover safe.
- The LLM step runs offline-deterministic in the benchmark on purpose:
  it measures recovery mechanics, and 30 live model calls would
  measure API latency instead. The live model path is exercised by
  the demo and UI.

## The honest limit: no exactly-once

Anyone promising **exactly-once execution** across a crash is selling
something. If a worker applies an external side effect (charges a
card) and dies *before* checkpointing it, recovery cannot know whether
the charge landed. This runtime gives you the strongest honest
guarantee instead:

- **At-least-once step execution** — a step may run more than once
  (the in-flight step always does after a kill).
- **Idempotent effects** — send the stable `job:step` key downstream
  (payment providers, email APIs, and your own tables can all
  deduplicate on it), and the *effect* happens once even if the step
  ran twice.
- **Fencing** — a zombie worker can never overwrite the new owner's
  checkpoints or completion.

Exactly-once *effects* are achievable only when the downstream system
honors idempotency keys. Where it doesn't, no runtime can save you —
and this one won't pretend otherwise.

## Build an application on top of it

Define steps as plain functions; the runtime handles ownership,
leases, checkpoints, recovery, fencing, and retry limits:

```python
from agent_recovery_runtime import Step, Store, Worker
from agent_recovery_runtime.schemas import StepResult

def fetch_invoice(ctx):
    return StepResult(output={"invoice_id": "inv_123", "amount": 4200},
                      effect={"record": "invoice_fetched"})

def charge_card(ctx):
    amount = ctx.outputs["fetch_invoice"]["amount"]
    # Send f"{ctx.job_id}:charge_card" as the idempotency key to your
    # payment provider, so a recovery retry can never double-charge.
    return StepResult(output={"charged": amount},
                      effect={"record": "card_charged", "amount": amount})

def send_receipt(ctx):
    return StepResult(output={"receipt_sent": True},
                      effect={"record": "receipt_sent"})

store = Store("jobs.db")
job = store.create_job("bill_customer", {"customer": "Acme"}, max_attempts=3)
steps = [Step("fetch_invoice", fetch_invoice),
         Step("charge_card", charge_card),
         Step("send_receipt", send_receipt)]

Worker(store, steps, "worker-1").run_job(job.id)          # run it
Worker(store, steps, "worker-2").recover_abandoned()      # resume the dead
```

Install as a library with `pip install .`. Full runnable version:
[`examples/build_your_app.py`](examples/build_your_app.py).

## Architecture

```mermaid
flowchart LR
    J[Job persisted<br/>payload · attempts] --> C[Claim<br/>lease + fencing token]
    C --> W[Worker<br/>heartbeat loop]
    W --> S1[Step] --> CP[(Checkpoint +<br/>idempotent effect)]
    CP --> S2[Next step]
    W -. SIGKILL .-> X[Lease expires<br/>job abandoned]
    X --> R[New worker<br/>token + 1]
    R -->|skip checkpointed steps| S2
    W -. zombie commit<br/>old token .-> F[Fencing<br/>rejected]
```

The deciding core — claiming, leasing, fencing, checkpointing, retry
limits — is deterministic code in `store.py` and `runtime.py`. The LLM,
when configured, only drafts prose inside one step; it cannot steer
recovery. System prompts live in their own inspectable module
(`prompts.py`, also shown in the UI); guardrails (`guardrails.py`)
apply a scope lock and prompt-injection screen before any step runs,
and a refusal is non-retryable — it dead-letters immediately instead
of burning attempts.

**Storage:** SQLite in WAL mode, zero dependencies, so the demo runs
anywhere and state genuinely survives process death. The schema maps
directly onto Postgres for production (claim with
`SELECT ... FOR UPDATE SKIP LOCKED`, same lease/fencing columns).

**Live model (optional):** Gemini via REST, model from
`RECOVERY_MODEL` (default `gemini-3.5-flash-lite`). Set
`GEMINI_API_KEY`. Without it, drafting is extractive and honestly
labeled `offline-deterministic`.

## Project layout

```text
src/agent_recovery_runtime/
  store.py        jobs, leases, heartbeats, checkpoints, effects, fencing
  runtime.py      Worker: claim → heartbeat → step → checkpoint → complete
  agent.py        the six-step briefing workflow (step 3 = live LLM)
  worker_main.py  worker process entry point (the thing that gets killed)
  benchmark.py    SIGKILL-at-every-boundary benchmark, three strategies
  guardrails.py   scope lock + injection screen + draft validation
  prompts.py      system prompts, separate and inspectable
  llm.py          live Gemini client (stdlib REST) + offline fallback
  ui.py           live UI: workflow graph + Kill Worker button
  cli.py          demo / benchmark / ui commands
examples/         demo.py · ui.py · build_your_app.py
tests/            19 tests, including real process-kill trials
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

19 tests covering: single-claim exclusivity, heartbeat extension,
lease expiry and abandoned detection, heartbeat-after-expiry
rejection, fencing-token increments, zombie commit/completion
rejection, checkpoint resume skipping finished steps, duplicate-effect
suppression, retry-then-succeed, retry-limit dead-lettering,
non-retryable guardrail refusals, and one real SIGKILL trial per
benchmark strategy.

## Limits

- Single-store design: one SQLite file (or one Postgres) is the source
  of truth. No multi-region active-active claiming.
- Steps are sequential. Parallel branches would need per-branch
  checkpoints and join semantics.
- Lease timing is a trade-off you must tune: too short and slow
  workers get fenced mid-step (safe, but wasteful); too long and
  recovery waits. Fencing makes either choice *correct*, not free.
- Exactly-once effects require downstream idempotency support (see
  above). This runtime supplies the keys and the discipline; it
  cannot deduplicate inside a system that refuses to.

## License

MIT
