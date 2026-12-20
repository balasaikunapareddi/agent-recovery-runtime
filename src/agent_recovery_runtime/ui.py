"""Live UI: watch a real worker process run, kill it, watch recovery.

The Kill Worker button sends SIGKILL to an actual worker subprocess —
no cleanup, no graceful shutdown, exactly like unplugging the machine.
The job survives in the persistent store; when the dead worker's lease
expires, Recover starts a new worker that resumes from the last
checkpoint, skipping finished steps (including the live LLM call).

Run:  python3 examples/ui.py   ->  http://127.0.0.1:8766
With GEMINI_API_KEY set, step 3 calls the real model
(gemini-3.5-flash-lite by default); without it, the step is labeled
offline-deterministic. Nothing is mocked either way.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .agent import DEFAULT_PAYLOAD, STEP_DESCRIPTIONS, STEP_NAMES
from .llm import DEFAULT_MODEL
from .prompts import DRAFT_SYSTEM_PROMPT
from .store import Store

LEASE_SECONDS = 2.5
STEP_DELAY = 1.1


class App:
    def __init__(self):
        self.lock = threading.Lock()
        self._fresh()

    def _fresh(self):
        self.dir = Path(tempfile.mkdtemp(prefix="recovery-ui-"))
        self.db = self.dir / "jobs.db"
        self.ledger = self.dir / "ledger.jsonl"
        self.job_id = "briefing-job-1"
        self.proc: subprocess.Popen | None = None
        self.worker_seq = 0
        self.killed_at: float | None = None
        self.message = "Press Start job, then Kill Worker mid-flight."
        store = Store(self.db)
        store.create_job("prepare_briefing", DEFAULT_PAYLOAD,
                         max_attempts=5, job_id=self.job_id)
        store.close()

    def _spawn(self):
        self.worker_seq += 1
        worker_id = f"worker-{self.worker_seq}"
        env = dict(os.environ)
        src = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agent_recovery_runtime.worker_main",
             "--strategy", "checkpointed", "--db", str(self.db),
             "--job-id", self.job_id, "--worker-id", worker_id,
             "--ledger", str(self.ledger),
             "--step-delay", str(STEP_DELAY),
             "--lease-seconds", str(LEASE_SECONDS),
             "--heartbeat-seconds", "0.5"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return worker_id

    def start(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.message = "A worker is already running."
                return
            worker = self._spawn()
            self.message = f"{worker} claimed the job. Kill it mid-flight!"

    def kill(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.send_signal(signal.SIGKILL)
                self.proc.wait()
                self.killed_at = time.time()
                self.message = (
                    "Worker SIGKILLed — no cleanup ran. Watch the lease: "
                    "heartbeats stopped, so ownership will expire and the "
                    "job becomes abandoned, then recoverable.")
            else:
                self.message = "No live worker to kill."

    def recover(self):
        with self.lock:
            store = Store(self.db)
            job = store.get_job(self.job_id)
            store.close()
            if job.status == "completed":
                self.message = "Job already completed."
                return
            if (job.status == "running" and job.lease_expires_at
                    and job.lease_expires_at > time.time()):
                self.message = (
                    "Lease still valid — the old worker might just be "
                    "slow. Recovery must wait for expiry, or two workers "
                    "would run the same job.")
                return
            worker = self._spawn()
            self.message = (
                f"{worker} recovered the abandoned job with a higher "
                "fencing token and resumes from the last checkpoint.")

    def reset(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self._fresh()

    def state(self) -> dict:
        store = Store(self.db)
        job = store.get_job(self.job_id)
        checkpoints = {c.step_index: c for c in store.checkpoints(self.job_id)}
        effects = store.effects(self.job_id)
        events = store.events(self.job_id)
        store.close()
        now = time.time()
        lease_live = bool(job.lease_expires_at and job.lease_expires_at > now)
        abandoned = job.status == "running" and not lease_live
        steps = []
        for i, name in enumerate(STEP_NAMES):
            if i in checkpoints:
                state = "checkpointed"
            elif job.status == "running" and lease_live and i == len(checkpoints):
                state = "running"
            elif abandoned and i == len(checkpoints):
                state = "interrupted"
            else:
                state = "pending"
            steps.append({
                "name": name, "description": STEP_DESCRIPTIONS[name],
                "state": state,
                "token": (checkpoints[i].fencing_token
                          if i in checkpoints else None),
            })
        draft = None
        if 2 in checkpoints:
            draft = checkpoints[2].output
        return {
            "message": self.message,
            "job_status": job.status,
            "attempts": job.attempts,
            "max_attempts": job.max_attempts,
            "lease_owner": job.lease_owner,
            "fencing_token": job.fencing_token,
            "lease_expires_in": (round(job.lease_expires_at - now, 1)
                                 if job.lease_expires_at else None),
            "heartbeat_age": (round(now - job.heartbeat_at, 1)
                              if job.heartbeat_at else None),
            "abandoned": abandoned,
            "worker_alive": bool(self.proc and self.proc.poll() is None),
            "steps": steps,
            "effects": [{"key": e.idempotency_key, "step": e.step_name}
                        for e in effects],
            "events": events[-14:],
            "draft": draft,
            "llm_mode": (f"live:{os.environ.get('RECOVERY_MODEL', DEFAULT_MODEL)}"
                         if (os.environ.get("GEMINI_API_KEY")
                             or os.environ.get("GOOGLE_API_KEY"))
                         else "offline-deterministic (no API key set)"),
        }


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Agent Recovery Runtime — kill the worker, keep the job</title>
<style>
 body{font-family:system-ui,sans-serif;margin:0;background:#f6f8fb;color:#16233a}
 header{background:#10243e;color:#fff;padding:22px 32px}
 header h1{margin:0;font-size:26px} header p{margin:6px 0 0;color:#f0a35e;font-size:16px}
 main{max-width:1180px;margin:0 auto;padding:22px}
 .bar{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}
 button{font-size:15px;padding:10px 18px;border-radius:8px;border:1px solid #b9c6d8;
  background:#fff;cursor:pointer;font-weight:600}
 button.primary{background:#10243e;color:#fff;border-color:#10243e}
 button.kill{background:#c0392b;color:#fff;border-color:#c0392b}
 button.recover{background:#1e7d46;color:#fff;border-color:#1e7d46}
 .msg{background:#fff;border:1px solid #d7e0ec;border-left:5px solid #f0a35e;
  padding:12px 16px;border-radius:8px;margin-bottom:16px;font-size:15px}
 .graph{display:flex;align-items:stretch;gap:0;margin:18px 0;overflow-x:auto}
 .node{flex:1;min-width:120px;background:#fff;border:2px solid #b9c6d8;border-radius:12px;
  padding:12px;text-align:center}
 .node .n{font-weight:700;font-size:14px} .node .d{font-size:12px;color:#5a6b82;margin-top:4px}
 .node .s{margin-top:8px;font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.04em}
 .node.checkpointed{border-color:#1e7d46;background:#eaf6ee}
 .node.checkpointed .s{color:#1e7d46}
 .node.running{border-color:#f0a35e;background:#fdf3e7}
 .node.running .s{color:#b96a14}
 .node.interrupted{border-color:#c0392b;background:#fdeeec}
 .node.interrupted .s{color:#c0392b}
 .arrow{align-self:center;padding:0 6px;color:#8496ad;font-size:20px}
 .grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
 .card{background:#fff;border:1px solid #d7e0ec;border-radius:10px;padding:14px 18px}
 .card h3{margin:0 0 10px;font-size:15px}
 .kv{display:flex;justify-content:space-between;padding:3px 0;font-size:14px}
 .kv b{font-variant-numeric:tabular-nums}
 ul{margin:0;padding-left:18px;font-size:13px;line-height:1.55}
 .log{font-family:ui-monospace,monospace;font-size:12px;line-height:1.6;white-space:pre-wrap}
 .badge{display:inline-block;background:#10243e;color:#fff;border-radius:20px;
  padding:3px 12px;font-size:13px;font-weight:600}
 details{margin-top:16px;background:#fff;border:1px solid #d7e0ec;border-radius:10px;padding:12px 18px}
 pre{white-space:pre-wrap;font-size:13px}
</style></head><body>
<header><h1>I unplugged my AI halfway. What happened next?</h1>
<p>Durable execution: leases, heartbeats, checkpoints, fencing tokens — kill the real worker and watch the job survive.</p></header>
<main>
 <div class="bar">
  <button class="primary" onclick="act('start')">▶ Start job</button>
  <button class="kill" onclick="act('kill')">✕ Kill Worker (SIGKILL)</button>
  <button class="recover" onclick="act('recover')">↻ Recover with new worker</button>
  <button onclick="act('reset')">Reset</button>
  <span class="badge" id="llm"></span>
 </div>
 <div class="msg" id="msg"></div>
 <div class="graph" id="graph"></div>
 <div class="grid">
  <div class="card"><h3>Ownership (lease)</h3><div id="lease"></div></div>
  <div class="card"><h3>Side effects applied (idempotency keys)</h3><ul id="effects"></ul></div>
  <div class="card"><h3>Event log</h3><div class="log" id="events"></div></div>
  <div class="card"><h3>Briefing draft (step 3 output)</h3><div id="draft" style="font-size:14px;line-height:1.55">Not drafted yet.</div></div>
 </div>
 <details><summary><b>System prompt for the LLM step</b> (prompts.py — inspectable, never inline)</summary>
 <pre id="prompt"></pre></details>
</main>
<script>
async function act(name){ await fetch('/api/'+name,{method:'POST'}); refresh(); }
async function refresh(){
 const s = await (await fetch('/api/state')).json();
 document.getElementById('msg').textContent = s.message;
 document.getElementById('llm').textContent = 'LLM step: ' + s.llm_mode;
 document.getElementById('graph').innerHTML = s.steps.map((st,i)=>
   (i?'<div class="arrow">→</div>':'') +
   `<div class="node ${st.state}"><div class="n">${i+1}. ${st.name}</div>
    <div class="d">${st.description}</div>
    <div class="s">${st.state}${st.token? ' · token '+st.token:''}</div></div>`).join('');
 const rows = [['Job status', s.job_status + (s.abandoned?' — ABANDONED (lease expired)':'')],
  ['Lease owner', s.lease_owner || '—'], ['Fencing token', s.fencing_token],
  ['Lease expires in', s.lease_expires_in==null?'—':s.lease_expires_in+'s'],
  ['Last heartbeat', s.heartbeat_age==null?'—':s.heartbeat_age+'s ago'],
  ['Attempts', s.attempts+' / '+s.max_attempts],
  ['Worker process', s.worker_alive?'alive':'dead']];
 document.getElementById('lease').innerHTML =
   rows.map(r=>`<div class="kv"><span>${r[0]}</span><b>${r[1]}</b></div>`).join('');
 document.getElementById('effects').innerHTML =
   s.effects.length ? s.effects.map(e=>`<li>${e.step} <code>${e.key}</code></li>`).join('')
                    : '<li>None yet</li>';
 document.getElementById('events').textContent =
   s.events.map(e=>'• '+e.kind+': '+e.detail).join('\\n');
 if(s.draft) document.getElementById('draft').textContent =
   s.draft.draft + '  ['+s.draft.mode+']';
}
document.getElementById('prompt').textContent = __PROMPT__;
refresh(); setInterval(refresh, 500);
</script></body></html>"""


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body: bytes, content_type: str):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/api/state":
                self._send(json.dumps(app.state()).encode(),
                           "application/json")
            else:
                page = PAGE.replace("__PROMPT__",
                                    json.dumps(DRAFT_SYSTEM_PROMPT))
                self._send(page.encode(), "text/html; charset=utf-8")

        def do_POST(self):
            action = self.path.rsplit("/", 1)[-1]
            if action in ("start", "kill", "recover", "reset"):
                getattr(app, action)()
            self._send(json.dumps({"ok": True}).encode(), "application/json")

    return Handler


def serve(port: int = 8766) -> None:
    app = App()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    print(f"Agent Recovery Runtime UI: http://127.0.0.1:{port}")
    print("Start the job, kill the worker mid-flight, then recover it.")
    server.serve_forever()


if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "8766")))
