# Contributing

Run the tests before submitting: `python3 -m unittest discover -s tests -v`.
Recovery claims need evidence: if you change leasing, checkpointing, or
fencing, add a test that kills a real worker process or simulates a zombie
worker with a stale fencing token. No exactly-once claims without a
downstream idempotency story.
