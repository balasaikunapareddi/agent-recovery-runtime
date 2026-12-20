"""Agent Recovery Runtime — durable execution for AI agents.

Persistent ownership, leases, heartbeats, checkpoints, abandoned
recovery, retry limits, and fencing tokens, so killing a worker mid-job
loses the worker, never the job — and never repeats finished work or
duplicates side effects. At-least-once execution with idempotent
effects; no exactly-once overclaim (see README).
"""
from .agent import DEFAULT_PAYLOAD, STEP_NAMES, build_steps
from .runtime import NonRetryableError, Step, StepContext, Worker
from .schemas import FencingError, Job, Lease, RunReport, StepResult
from .store import Store

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_PAYLOAD", "STEP_NAMES", "build_steps",
    "NonRetryableError", "Step", "StepContext", "Worker",
    "FencingError", "Job", "Lease", "RunReport", "StepResult",
    "Store", "__version__",
]
