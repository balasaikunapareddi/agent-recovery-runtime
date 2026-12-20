"""The worker runtime: claim -> heartbeat -> step -> checkpoint -> complete.

A worker is disposable. All durable state lives in the store, so a worker
can be killed at any instant (``kill -9``, unplugged machine, crashed
container) and another worker resumes the job from its last checkpoint.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .schemas import FencingError, LeaseLostError, RunReport, StepResult
from .store import Store


@dataclass
class Step:
    name: str
    fn: Callable[["StepContext"], StepResult]
    description: str = ""


@dataclass
class StepContext:
    job_id: str
    payload: dict[str, Any]
    outputs: dict[str, dict[str, Any]]  # step_name -> checkpointed output
    worker_id: str
    fencing_token: int
    attempt: int


class Worker:
    def __init__(
        self, store: Store, steps: list[Step], worker_id: str,
        lease_seconds: float = 5.0, heartbeat_seconds: float = 1.0,
    ):
        self.store = store
        self.steps = steps
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds

    def run_job(self, job_id: str) -> RunReport | None:
        """Claim and run one job. Returns None if the job is owned by a
        live worker, already finished, or dead-lettered."""
        lease = self.store.claim(job_id, self.worker_id, self.lease_seconds)
        if lease is None:
            return None
        report = RunReport(job_id=job_id, worker_id=self.worker_id,
                           fencing_token=lease.fencing_token,
                           status="running")
        stop = threading.Event()
        lost = threading.Event()

        def _heartbeat() -> None:
            # Own connection: sqlite connections are not shared across
            # threads, and a real deployment heartbeats from its own
            # process anyway.
            beat_store = Store(self.store.db_path)
            try:
                while not stop.wait(self.heartbeat_seconds):
                    if not beat_store.heartbeat(lease, self.lease_seconds):
                        lost.set()
                        return
            finally:
                beat_store.close()

        beater = threading.Thread(target=_heartbeat, daemon=True)
        beater.start()
        try:
            job = self.store.get_job(job_id)
            done = {c.step_index: c for c in self.store.checkpoints(job_id)}
            outputs = {c.step_name: c.output for c in done.values()}
            for index, step in enumerate(self.steps):
                if index in done:
                    # Finished by a previous (possibly dead) worker.
                    # Skipping it is the whole point of checkpointing:
                    # no repeated LLM call, no repeated side effect.
                    report.skipped_steps.append(step.name)
                    continue
                if lost.is_set():
                    raise LeaseLostError(
                        f"{self.worker_id} lost its lease mid-job")
                ctx = StepContext(
                    job_id=job_id, payload=job.payload, outputs=outputs,
                    worker_id=self.worker_id,
                    fencing_token=lease.fencing_token,
                    attempt=lease.attempt,
                )
                result = step.fn(ctx)
                # Fencing is checked inside commit_step: if this worker
                # was replaced while the step ran, the commit is rejected.
                self.store.commit_step(
                    lease, index, step.name, result.output, result.effect)
                outputs[step.name] = result.output
                report.executed_steps.append(step.name)
            self.store.complete(lease, {"outputs": outputs})
            report.status = "completed"
            return report
        except FencingError as exc:
            report.status = "fenced"
            report.error = str(exc)
            return report
        except LeaseLostError as exc:
            report.status = "lease_lost"
            report.error = str(exc)
            return report
        except NonRetryableError as exc:
            report.status = self.store.fail(lease, str(exc), retryable=False)
            report.error = str(exc)
            return report
        except Exception as exc:  # retryable step failure
            report.status = self.store.fail(lease, f"{type(exc).__name__}: {exc}")
            report.error = str(exc)
            return report
        finally:
            stop.set()
            beater.join(timeout=2.0)

    def recover_abandoned(self) -> list[RunReport]:
        """Find jobs whose worker died (lease expired) and resume them."""
        reports = []
        for job in self.store.abandoned_jobs():
            report = self.run_job(job.id)
            if report is not None:
                reports.append(report)
        return reports


class NonRetryableError(RuntimeError):
    """A failure retrying cannot fix (e.g. guardrail refusal)."""


def wait_for_lease_expiry(store: Store, job_id: str,
                          timeout: float = 30.0) -> bool:
    """Block until the job's lease expires (its worker is presumed dead)
    or the job reaches a terminal state."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = store.get_job(job_id)
        if job.status in ("completed", "dead", "pending"):
            return True
        if job.lease_expires_at and job.lease_expires_at <= time.time():
            return True
        time.sleep(0.05)
    return False
