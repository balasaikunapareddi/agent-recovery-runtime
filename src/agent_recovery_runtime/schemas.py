"""Typed schemas for jobs, leases, checkpoints, and effects."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class FencingError(RuntimeError):
    """A stale worker (old fencing token / expired lease) tried to commit.

    This is the guard that stops a zombie worker — one that was paused,
    partitioned, or presumed dead and later wakes up — from overwriting
    the work of the worker that legitimately took over.
    """


class LeaseLostError(RuntimeError):
    """The worker no longer holds a valid lease for the job."""


@dataclass
class Lease:
    job_id: str
    worker_id: str
    fencing_token: int
    expires_at: float
    attempt: int


@dataclass
class Job:
    id: str
    name: str
    payload: dict[str, Any]
    status: str  # pending | running | completed | failed | dead
    attempts: int
    max_attempts: int
    fencing_token: int
    lease_owner: str | None
    lease_expires_at: float | None
    heartbeat_at: float | None
    result: dict[str, Any] | None = None
    error: str | None = None


@dataclass
class Checkpoint:
    job_id: str
    step_index: int
    step_name: str
    output: dict[str, Any]
    fencing_token: int
    committed_at: float


@dataclass
class Effect:
    idempotency_key: str
    job_id: str
    step_name: str
    effect: dict[str, Any]
    fencing_token: int
    applied_at: float


@dataclass
class StepResult:
    output: dict[str, Any]
    effect: dict[str, Any] | None = None


@dataclass
class RunReport:
    job_id: str
    worker_id: str
    fencing_token: int
    status: str
    executed_steps: list[str] = field(default_factory=list)
    skipped_steps: list[str] = field(default_factory=list)
    error: str | None = None
