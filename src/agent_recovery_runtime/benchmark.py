"""Kill-the-worker benchmark: real processes, real SIGKILL, real numbers.

For each strategy and each kill boundary (kill the worker process with
SIGKILL after step k of 6 has applied its side effect, while step k+1 is
in flight), then attempt recovery and measure:

- **completed** — did the job eventually finish all six steps?
- **lost** — jobs that never finished (the in-memory baseline's fate).
- **repeated steps** — step executions beyond the first (wasted work,
  including re-bought LLM calls).
- **duplicate effects** — downstream side effects applied more than once
  (the briefing published twice, the customer notified twice).
- **recovery time** — seconds from SIGKILL to job completion (includes
  waiting for the dead worker's lease to expire).

The LLM step runs offline-deterministic here on purpose: this benchmark
measures recovery mechanics, and 30 live model calls would measure API
latency instead. The live model path is exercised by the demo and UI.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from .agent import DEFAULT_PAYLOAD, STEP_NAMES
from .store import Store

STRATEGIES = ["in_memory", "whole_job", "checkpointed"]
LABELS = {
    "in_memory": "In-memory (no persistence)",
    "whole_job": "Persistent queue, whole-job retry",
    "checkpointed": "Checkpointed lease recovery (this runtime)",
}


def _worker_cmd(strategy: str, db: Path, job_id: str, worker_id: str,
                ledger: Path, step_delay: float, lease: float) -> list[str]:
    return [
        sys.executable, "-m", "agent_recovery_runtime.worker_main",
        "--strategy", strategy, "--db", str(db), "--job-id", job_id,
        "--worker-id", worker_id, "--ledger", str(ledger),
        "--step-delay", str(step_delay), "--lease-seconds", str(lease),
        "--heartbeat-seconds", "0.2",
    ]


def _env() -> dict:
    env = dict(os.environ)
    env.pop("GEMINI_API_KEY", None)  # benchmark isolates recovery mechanics
    env.pop("GOOGLE_API_KEY", None)
    src = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _ledger_entries(ledger: Path) -> list[dict]:
    if not ledger.exists():
        return []
    return [json.loads(line) for line in
            ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


def _effect_count(ledger: Path) -> int:
    return sum(1 for e in _ledger_entries(ledger) if e["type"] == "effect")


def run_trial(strategy: str, boundary: int, step_delay: float = 0.15,
              lease_seconds: float = 0.8) -> dict:
    """Kill a real worker process after `boundary` steps, then recover."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        db, ledger = tmp / "jobs.db", tmp / "ledger.jsonl"
        job_id = f"bench-{strategy}-{boundary}"
        if strategy != "in_memory":
            store = Store(db)
            store.create_job("prepare_briefing", DEFAULT_PAYLOAD,
                             max_attempts=5, job_id=job_id)
            store.close()
        env = _env()
        proc = subprocess.Popen(
            _worker_cmd(strategy, db, job_id, "worker-1", ledger,
                        step_delay, lease_seconds),
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while _effect_count(ledger) < boundary:
            if proc.poll() is not None or time.time() > deadline:
                break
            time.sleep(0.005)
        kill_at = time.time()
        proc.send_signal(signal.SIGKILL)  # unplug it. No cleanup, no flush.
        proc.wait()

        completed = False
        recovery_time = None
        if strategy == "in_memory":
            # Nothing persisted the job. There is nothing to recover.
            completed = False
        else:
            # Wait for the dead worker's lease to expire, then a new
            # worker recovers the abandoned job.
            store = Store(db)
            while time.time() < deadline:
                job = store.get_job(job_id)
                if job.lease_expires_at and job.lease_expires_at <= time.time():
                    break
                time.sleep(0.02)
            store.close()
            proc2 = subprocess.Popen(
                _worker_cmd(strategy, db, job_id, "worker-2", ledger,
                            step_delay, lease_seconds),
                env=env, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            proc2.wait(timeout=60)
            store = Store(db)
            completed = store.get_job(job_id).status == "completed"
            store.close()
            if completed:
                recovery_time = time.time() - kill_at

        entries = _ledger_entries(ledger)
        execs = Counter(e["step"] for e in entries if e["type"] == "exec")
        effects = Counter(e["step"] for e in entries if e["type"] == "effect")
        return {
            "strategy": strategy,
            "boundary": boundary,
            "completed": completed,
            "lost": not completed,
            "repeated_steps": sum(max(0, c - 1) for c in execs.values()),
            "duplicate_effects": sum(max(0, c - 1) for c in effects.values()),
            "effects_applied": sum(effects.values()),
            "steps_done": len([s for s in STEP_NAMES if effects[s] >= 1]),
            "recovery_time_s": (round(recovery_time, 2)
                                if recovery_time is not None else None),
        }


def run_benchmark(reps: int = 2, boundaries: range = range(1, 6),
                  step_delay: float = 0.15) -> dict:
    trials = []
    for strategy in STRATEGIES:
        for boundary in boundaries:
            for _ in range(reps):
                trials.append(run_trial(strategy, boundary,
                                        step_delay=step_delay))
    summary = {}
    for strategy in STRATEGIES:
        rows = [t for t in trials if t["strategy"] == strategy]
        times = [t["recovery_time_s"] for t in rows
                 if t["recovery_time_s"] is not None]
        summary[strategy] = {
            "label": LABELS[strategy],
            "trials": len(rows),
            "completed": sum(t["completed"] for t in rows),
            "lost": sum(t["lost"] for t in rows),
            "repeated_steps": sum(t["repeated_steps"] for t in rows),
            "duplicate_effects": sum(t["duplicate_effects"] for t in rows),
            "avg_recovery_time_s": (round(sum(times) / len(times), 2)
                                    if times else None),
        }
    return {"trials": trials, "summary": summary}


def format_summary(result: dict) -> str:
    lines = [
        "| Strategy | Trials | Completed | Lost | Repeated steps | "
        "Duplicate effects | Avg recovery |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for strategy in STRATEGIES:
        s = result["summary"][strategy]
        avg = (f"{s['avg_recovery_time_s']}s"
               if s["avg_recovery_time_s"] is not None else "never")
        lines.append(
            f"| {s['label']} | {s['trials']} | {s['completed']} | "
            f"{s['lost']} | {s['repeated_steps']} | "
            f"{s['duplicate_effects']} | {avg} |")
    return "\n".join(lines)
