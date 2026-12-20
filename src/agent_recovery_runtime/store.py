"""Persistent store: jobs, leases, heartbeats, checkpoints, effects.

SQLite (WAL mode) so the whole runtime runs with zero dependencies and the
state survives the worker process being killed — which is the entire point.
The same schema maps directly onto Postgres in production
(``SELECT ... FOR UPDATE SKIP LOCKED`` for claiming).

Core invariants enforced here, in transactions, by deterministic code:

1. **Persistent ownership** — a job lives in the store, not in a worker's
   memory. Killing a worker loses the worker, never the job.
2. **Leases + heartbeats** — a worker owns a job only until its lease
   expires; it must heartbeat to keep ownership. A dead worker stops
   heartbeating, the lease lapses, and the job becomes reclaimable
   (abandoned recovery).
3. **Fencing tokens** — every claim increments a monotonic token. Commits
   carrying an old token are rejected, so a zombie worker that wakes up
   after being replaced cannot overwrite the new owner's work.
4. **Checkpoints** — each finished step's output is committed before the
   next step starts. Recovery resumes after the last checkpoint instead
   of redoing finished work.
5. **Idempotent effects** — each step's side effect is recorded under a
   stable idempotency key (``job:step``). Re-committing the same step is
   a no-op, not a duplicate.
6. **Retry limits** — attempts are counted at claim time; a job that
   exhausts ``max_attempts`` is dead-lettered, not retried forever.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .schemas import Checkpoint, Effect, FencingError, Job, Lease

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    fencing_token INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_expires_at REAL,
    heartbeat_at REAL,
    result_json TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    job_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    step_name TEXT NOT NULL,
    output_json TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    committed_at REAL NOT NULL,
    PRIMARY KEY (job_id, step_index)
);
CREATE TABLE IF NOT EXISTS effects (
    idempotency_key TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    step_name TEXT NOT NULL,
    effect_json TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    applied_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


class Store:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._conn = sqlite3.connect(self.db_path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- jobs ------------------------------------------------------------
    def create_job(
        self, name: str, payload: dict[str, Any], max_attempts: int = 3,
        job_id: str | None = None,
    ) -> Job:
        job_id = job_id or uuid.uuid4().hex[:12]
        now = time.time()
        with self._conn:
            self._conn.execute(
                "INSERT INTO jobs (id, name, payload_json, max_attempts,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, name, json.dumps(payload), max_attempts, now, now),
            )
            self._event(job_id, "created", f"job '{name}' persisted")
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> Job:
        row = self._conn.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown job {job_id}")
        return self._to_job(row)

    def list_jobs(self) -> list[Job]:
        rows = self._conn.execute(
            "SELECT * FROM jobs ORDER BY created_at"
        ).fetchall()
        return [self._to_job(r) for r in rows]

    @staticmethod
    def _to_job(row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"], name=row["name"],
            payload=json.loads(row["payload_json"]),
            status=row["status"], attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            fencing_token=row["fencing_token"],
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            heartbeat_at=row["heartbeat_at"],
            result=json.loads(row["result_json"]) if row["result_json"] else None,
            error=row["error"],
        )

    # -- leasing ---------------------------------------------------------
    def claim(
        self, job_id: str, worker_id: str, lease_seconds: float = 5.0,
        now: float | None = None,
    ) -> Lease | None:
        """Claim a job if it is pending, retryable, or abandoned (its lease
        expired). Returns None if another worker holds a live lease, the
        job is finished, or it has exhausted its retry limit (in which
        case it is dead-lettered). Each successful claim increments the
        fencing token."""
        now = time.time() if now is None else now
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            row = cur.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job {job_id}")
            if row["status"] in ("completed", "dead"):
                cur.execute("COMMIT")
                return None
            lease_live = (
                row["status"] == "running"
                and row["lease_expires_at"] is not None
                and row["lease_expires_at"] > now
            )
            if lease_live:
                cur.execute("COMMIT")
                return None
            if row["attempts"] >= row["max_attempts"]:
                cur.execute(
                    "UPDATE jobs SET status='dead', lease_owner=NULL,"
                    " lease_expires_at=NULL, error=?, updated_at=?"
                    " WHERE id=?",
                    (f"retry limit exhausted ({row['attempts']}/"
                     f"{row['max_attempts']} attempts)", now, job_id),
                )
                self._event(job_id, "dead_lettered",
                            f"attempts {row['attempts']}/{row['max_attempts']}")
                cur.execute("COMMIT")
                return None
            abandoned = row["status"] == "running"
            token = row["fencing_token"] + 1
            attempt = row["attempts"] + 1
            expires = now + lease_seconds
            cur.execute(
                "UPDATE jobs SET status='running', attempts=?,"
                " fencing_token=?, lease_owner=?, lease_expires_at=?,"
                " heartbeat_at=?, error=NULL, updated_at=? WHERE id=?",
                (attempt, token, worker_id, expires, now, now, job_id),
            )
            kind = "recovered" if abandoned else "claimed"
            detail = (
                f"{worker_id} took over abandoned job (previous owner "
                f"{row['lease_owner']}, lease expired); fencing token "
                f"{row['fencing_token']} -> {token}, attempt {attempt}"
                if abandoned else
                f"{worker_id} claimed job; fencing token {token}, "
                f"attempt {attempt}"
            )
            self._event(job_id, kind, detail)
            cur.execute("COMMIT")
            return Lease(job_id=job_id, worker_id=worker_id,
                         fencing_token=token, expires_at=expires,
                         attempt=attempt)
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def heartbeat(
        self, lease: Lease, lease_seconds: float = 5.0,
        now: float | None = None,
    ) -> bool:
        """Extend the lease. Returns False if the lease was lost (expired
        or taken over) — the worker must stop and must not commit."""
        now = time.time() if now is None else now
        with self._conn:
            cur = self._conn.execute(
                "UPDATE jobs SET lease_expires_at=?, heartbeat_at=?,"
                " updated_at=? WHERE id=? AND lease_owner=?"
                " AND fencing_token=? AND status='running'"
                " AND lease_expires_at > ?",
                (now + lease_seconds, now, now, lease.job_id,
                 lease.worker_id, lease.fencing_token, now),
            )
            if cur.rowcount == 1:
                lease.expires_at = now + lease_seconds
                return True
            return False

    def _check_fence(self, cur: sqlite3.Cursor, lease: Lease, now: float) -> None:
        row = cur.execute(
            "SELECT lease_owner, fencing_token, lease_expires_at, status"
            " FROM jobs WHERE id=?", (lease.job_id,),
        ).fetchone()
        if (
            row is None or row["status"] != "running"
            or row["lease_owner"] != lease.worker_id
            or row["fencing_token"] != lease.fencing_token
            or (row["lease_expires_at"] or 0) <= now
        ):
            raise FencingError(
                f"stale worker {lease.worker_id} (token "
                f"{lease.fencing_token}) rejected: job is owned by "
                f"{row['lease_owner'] if row else None} "
                f"(token {row['fencing_token'] if row else None})"
            )

    # -- checkpoints + effects -------------------------------------------
    def commit_step(
        self, lease: Lease, step_index: int, step_name: str,
        output: dict[str, Any], effect: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> bool:
        """Atomically commit a step's checkpoint and its idempotent effect.

        Returns True if this commit applied the effect, False if the
        effect was already recorded under its idempotency key (a safe
        no-op, not a duplicate). Raises FencingError for a stale worker.
        """
        now = time.time() if now is None else now
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            self._check_fence(cur, lease, now)
            applied = False
            if effect is not None:
                key = f"{lease.job_id}:{step_name}"
                cur.execute(
                    "INSERT INTO effects (idempotency_key, job_id,"
                    " step_name, effect_json, fencing_token, applied_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(idempotency_key) DO NOTHING",
                    (key, lease.job_id, step_name, json.dumps(effect),
                     lease.fencing_token, now),
                )
                applied = cur.rowcount == 1
            cur.execute(
                "INSERT INTO checkpoints (job_id, step_index, step_name,"
                " output_json, fencing_token, committed_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(job_id, step_index) DO NOTHING",
                (lease.job_id, step_index, step_name, json.dumps(output),
                 lease.fencing_token, now),
            )
            self._event(
                lease.job_id, "checkpoint",
                f"step {step_index + 1} '{step_name}' checkpointed by "
                f"{lease.worker_id} (token {lease.fencing_token})"
                + ("" if effect is None else
                   "; effect applied" if applied else
                   "; effect already recorded — duplicate suppressed"),
            )
            cur.execute("COMMIT")
            return applied
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def checkpoints(self, job_id: str) -> list[Checkpoint]:
        rows = self._conn.execute(
            "SELECT * FROM checkpoints WHERE job_id=? ORDER BY step_index",
            (job_id,),
        ).fetchall()
        return [
            Checkpoint(job_id=r["job_id"], step_index=r["step_index"],
                       step_name=r["step_name"],
                       output=json.loads(r["output_json"]),
                       fencing_token=r["fencing_token"],
                       committed_at=r["committed_at"])
            for r in rows
        ]

    def effects(self, job_id: str) -> list[Effect]:
        rows = self._conn.execute(
            "SELECT * FROM effects WHERE job_id=? ORDER BY applied_at",
            (job_id,),
        ).fetchall()
        return [
            Effect(idempotency_key=r["idempotency_key"], job_id=r["job_id"],
                   step_name=r["step_name"],
                   effect=json.loads(r["effect_json"]),
                   fencing_token=r["fencing_token"],
                   applied_at=r["applied_at"])
            for r in rows
        ]

    # -- completion / failure --------------------------------------------
    def complete(self, lease: Lease, result: dict[str, Any],
                 now: float | None = None) -> None:
        now = time.time() if now is None else now
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            self._check_fence(cur, lease, now)
            cur.execute(
                "UPDATE jobs SET status='completed', result_json=?,"
                " lease_owner=NULL, lease_expires_at=NULL, updated_at=?"
                " WHERE id=?",
                (json.dumps(result), now, lease.job_id),
            )
            self._event(lease.job_id, "completed",
                        f"job completed by {lease.worker_id} "
                        f"(token {lease.fencing_token})")
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    def fail(self, lease: Lease, error: str, retryable: bool = True,
             now: float | None = None) -> str:
        """Record a failure. Retryable failures return the job to pending
        (until the attempt limit dead-letters it); non-retryable failures
        dead-letter immediately. Returns the new status."""
        now = time.time() if now is None else now
        job = self.get_job(lease.job_id)
        exhausted = job.attempts >= job.max_attempts
        status = "dead" if (not retryable or exhausted) else "pending"
        with self._conn:
            self._conn.execute(
                "UPDATE jobs SET status=?, error=?, lease_owner=NULL,"
                " lease_expires_at=NULL, updated_at=? WHERE id=?"
                " AND lease_owner=? AND fencing_token=?",
                (status, error, now, lease.job_id, lease.worker_id,
                 lease.fencing_token),
            )
            self._event(lease.job_id, "failed",
                        f"{lease.worker_id}: {error} -> {status}")
        return status

    # -- recovery scan ----------------------------------------------------
    def abandoned_jobs(self, now: float | None = None) -> list[Job]:
        """Jobs whose worker died or vanished: still marked running, but
        the lease (kept alive by heartbeats) has expired."""
        now = time.time() if now is None else now
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE status='running'"
            " AND lease_expires_at <= ? ORDER BY created_at", (now,),
        ).fetchall()
        return [self._to_job(r) for r in rows]

    def events(self, job_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT ts, kind, detail FROM events WHERE job_id=?"
            " ORDER BY id", (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _event(self, job_id: str, kind: str, detail: str) -> None:
        self._conn.execute(
            "INSERT INTO events (job_id, ts, kind, detail) VALUES (?, ?, ?, ?)",
            (job_id, time.time(), kind, detail),
        )
