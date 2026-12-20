#!/usr/bin/env python3
"""Build your own durable agent workflow on the runtime.

Define steps as plain functions returning StepResult(output, effect).
The runtime handles ownership, leases, checkpoints, recovery, fencing,
and retry limits. Kill this process mid-run and rerun it: finished steps
are skipped, side effects are not duplicated.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_recovery_runtime import Step, Store, Worker  # noqa: E402
from agent_recovery_runtime.schemas import StepResult  # noqa: E402


def fetch_invoice(ctx):
    # In your app: call your billing API here.
    return StepResult(
        output={"invoice_id": "inv_123", "amount": 4200},
        effect={"record": "invoice_fetched"})


def charge_card(ctx):
    amount = ctx.outputs["fetch_invoice"]["amount"]
    # Send ctx.job_id + step name as the idempotency key to your payment
    # provider, so a recovery retry can never double-charge.
    return StepResult(
        output={"charged": amount},
        effect={"record": "card_charged", "amount": amount,
                "idempotency_key": f"{ctx.job_id}:charge_card"})


def send_receipt(ctx):
    return StepResult(output={"receipt_sent": True},
                      effect={"record": "receipt_sent"})


def main():
    db = Path(__file__).parent / "my_app_jobs.db"
    store = Store(db)
    job = store.create_job("bill_customer", {"customer": "Acme"},
                           max_attempts=3)
    steps = [Step("fetch_invoice", fetch_invoice),
             Step("charge_card", charge_card),
             Step("send_receipt", send_receipt)]
    worker = Worker(store, steps, worker_id="my-worker-1",
                    lease_seconds=10, heartbeat_seconds=2)
    report = worker.run_job(job.id)
    print(report)
    print("effects:", [(e.step_name, e.idempotency_key)
                        for e in store.effects(job.id)])
    # A second worker recovering abandoned jobs looks like:
    #   Worker(store, steps, "my-worker-2").recover_abandoned()


if __name__ == "__main__":
    main()
