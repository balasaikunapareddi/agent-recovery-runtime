"""Worker process entry point — the thing the UI and benchmark kill.

Three strategies, same six-step workflow, so the benchmark compares
recovery designs, not workloads:

- ``checkpointed`` (this runtime): persistent job, lease + heartbeat,
  per-step checkpoints, idempotency keys, fencing tokens.
- ``whole_job`` (persistent queue baseline): the job survives in a queue,
  but there are no checkpoints and no idempotency keys — recovery reruns
  the whole job from step 1 and re-applies every side effect.
- ``in_memory`` (the naive baseline): the job lives only in this
  process's memory. Kill the process and the job is simply gone.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading

from .agent import DEFAULT_PAYLOAD, build_steps
from .runtime import StepContext, Worker
from .store import Store


def _run_whole_job(args) -> int:
    store = Store(args.db)
    lease = store.claim(args.job_id, args.worker_id, args.lease_seconds)
    if lease is None:
        print(json.dumps({"status": "not_claimed"}))
        return 0
    stop = threading.Event()

    def _beat() -> None:
        beat_store = Store(args.db)  # own connection per thread
        try:
            while not stop.wait(args.heartbeat_seconds):
                beat_store.heartbeat(lease, args.lease_seconds)
        finally:
            beat_store.close()

    beater = threading.Thread(target=_beat, daemon=True)
    beater.start()
    try:
        job = store.get_job(args.job_id)
        steps = build_steps(step_delay=args.step_delay,
                            ledger_path=args.ledger,
                            idempotent_effects=False)
        outputs: dict = {}
        for step in steps:  # no checkpoints: always from step 1
            ctx = StepContext(job_id=args.job_id, payload=job.payload,
                              outputs=outputs, worker_id=args.worker_id,
                              fencing_token=lease.fencing_token,
                              attempt=lease.attempt)
            result = step.fn(ctx)
            outputs[step.name] = result.output
        store.complete(lease, {"outputs": outputs})
        print(json.dumps({"status": "completed",
                          "executed": [s.name for s in steps]}))
        return 0
    finally:
        stop.set()
        beater.join(timeout=2.0)


def _run_in_memory(args) -> int:
    steps = build_steps(step_delay=args.step_delay,
                        ledger_path=args.ledger,
                        idempotent_effects=False)
    outputs: dict = {}
    for step in steps:  # job exists only in this process
        ctx = StepContext(job_id=args.job_id, payload=DEFAULT_PAYLOAD,
                          outputs=outputs, worker_id=args.worker_id,
                          fencing_token=0, attempt=1)
        result = step.fn(ctx)
        outputs[step.name] = result.output
    print(json.dumps({"status": "completed",
                      "executed": [s.name for s in steps]}))
    return 0


def _run_checkpointed(args) -> int:
    store = Store(args.db)
    steps = build_steps(step_delay=args.step_delay,
                        ledger_path=args.ledger,
                        idempotent_effects=True)
    worker = Worker(store, steps, worker_id=args.worker_id,
                    lease_seconds=args.lease_seconds,
                    heartbeat_seconds=args.heartbeat_seconds)
    report = worker.run_job(args.job_id)
    if report is None:
        print(json.dumps({"status": "not_claimed"}))
        return 0
    print(json.dumps({
        "status": report.status, "executed": report.executed_steps,
        "skipped": report.skipped_steps,
        "fencing_token": report.fencing_token, "error": report.error,
    }))
    return 0 if report.status == "completed" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="recovery-worker")
    parser.add_argument("--strategy", default="checkpointed",
                        choices=["checkpointed", "whole_job", "in_memory"])
    parser.add_argument("--db", default="recovery.db")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--lease-seconds", type=float, default=5.0)
    parser.add_argument("--heartbeat-seconds", type=float, default=1.0)
    parser.add_argument("--step-delay", type=float, default=0.0)
    parser.add_argument("--ledger", default=None)
    args = parser.parse_args(argv)
    if args.strategy == "whole_job":
        return _run_whole_job(args)
    if args.strategy == "in_memory":
        return _run_in_memory(args)
    return _run_checkpointed(args)


if __name__ == "__main__":
    sys.exit(main())
