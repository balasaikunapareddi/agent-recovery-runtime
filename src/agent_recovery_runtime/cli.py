"""CLI: demo (kill + recover, live model if key set), benchmark, ui."""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .agent import DEFAULT_PAYLOAD
from .benchmark import format_summary, run_benchmark
from .store import Store


def _spawn_worker(db: Path, job_id: str, worker_id: str, ledger: Path,
                  step_delay: float, lease: float) -> subprocess.Popen:
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.Popen(
        [sys.executable, "-m", "agent_recovery_runtime.worker_main",
         "--strategy", "checkpointed", "--db", str(db),
         "--job-id", job_id, "--worker-id", worker_id,
         "--ledger", str(ledger), "--step-delay", str(step_delay),
         "--lease-seconds", str(lease), "--heartbeat-seconds", "0.3"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)


def demo() -> int:
    """Start a job in a real worker process, SIGKILL it after the LLM
    step is checkpointed, then recover with a new worker."""
    live = bool(os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY"))
    print("=== Agent Recovery Runtime demo ===")
    print(f"LLM step: {'live ' + os.environ.get('RECOVERY_MODEL', 'gemini-3.5-flash-lite') if live else 'offline-deterministic (set GEMINI_API_KEY for the live model)'}")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        db, ledger = tmp / "jobs.db", tmp / "ledger.jsonl"
        store = Store(db)
        job = store.create_job("prepare_briefing", DEFAULT_PAYLOAD,
                               max_attempts=5)
        store.close()
        print(f"Job {job.id} persisted. Starting worker-1...")
        proc = _spawn_worker(db, job.id, "worker-1", ledger,
                             step_delay=0.8, lease=2.0)
        # Wait until the LLM step (step 3) is checkpointed, then unplug.
        while True:
            store = Store(db)
            done = [c.step_name for c in store.checkpoints(job.id)]
            store.close()
            if "llm_draft" in done:
                break
            if proc.poll() is not None:
                print("worker finished before kill point")
                return 1
            time.sleep(0.05)
        print(f"Checkpoints so far: {done}")
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        kill_at = time.time()
        print("worker-1 SIGKILLed mid-job. No cleanup ran.")
        print("Waiting for its lease to expire (heartbeats stopped)...")
        while True:
            store = Store(db)
            abandoned = store.abandoned_jobs()
            store.close()
            if abandoned:
                break
            time.sleep(0.05)
        print(f"Job detected abandoned after {time.time() - kill_at:.1f}s. "
              "Starting worker-2 to recover...")
        proc2 = _spawn_worker(db, job.id, "worker-2", ledger,
                              step_delay=0.8, lease=2.0)
        out, _ = proc2.communicate(timeout=120)
        print(f"worker-2 report: {out.strip()}")
        store = Store(db)
        final = store.get_job(job.id)
        effects = store.effects(job.id)
        print(f"\nJob status: {final.status} "
              f"(attempts {final.attempts}, fencing token "
              f"{final.fencing_token})")
        print(f"Side effects applied exactly once each: "
              f"{[e.step_name for e in effects]}")
        draft = final.result["outputs"]["llm_draft"]
        print(f"Briefing draft [{draft['mode']}]:\n{draft['draft']}")
        print("\nEvent log:")
        for event in store.events(job.id):
            print(f"  {event['kind']}: {event['detail']}")
        store.close()
        ok = final.status == "completed" and len(effects) == 6
        print("\nRESULT:", "recovered, nothing lost, nothing duplicated"
              if ok else "FAILED")
        return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-recovery-runtime")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("demo", help="kill a real worker mid-job and recover")
    bench = sub.add_parser("benchmark", help="kill-at-every-boundary benchmark")
    bench.add_argument("--reps", type=int, default=2)
    bench.add_argument("--json", action="store_true")
    ui = sub.add_parser("ui", help="live UI with a Kill Worker button")
    ui.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    if args.command == "benchmark":
        result = run_benchmark(reps=args.reps)
        print(json.dumps(result, indent=2) if args.json
              else format_summary(result))
        return 0
    if args.command == "ui":
        from .ui import serve
        serve(args.port)
        return 0
    return demo()


if __name__ == "__main__":
    sys.exit(main())
