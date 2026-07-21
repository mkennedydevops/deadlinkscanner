#!/usr/bin/env python3
"""RPM-themed web UI for the dead link checker.

Run:
    python web_ui.py
Then open http://127.0.0.1:5000 in a browser.
"""

import io
import os
import queue
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path

from flask import Flask, Response, jsonify, render_template_string, request

ROOT = Path(__file__).resolve().parent

app = Flask(__name__)

# In-memory job registry. Not durable, not multi-worker safe — this is a
# single-user local UI. Each job writes to its own temp directory that is
# deleted after the results are downloaded (or after JOB_TTL seconds).
JOBS: dict[str, dict] = {}
JOB_TTL = 60 * 60  # 1 hour


def _cleanup_job(job_id: str) -> None:
    job = JOBS.pop(job_id, None)
    if not job:
        return
    workdir = job.get("workdir")
    if workdir and os.path.isdir(workdir):
        shutil.rmtree(workdir, ignore_errors=True)


def _reaper() -> None:
    while True:
        time.sleep(300)
        now = time.time()
        for jid, job in list(JOBS.items()):
            if now - job.get("created", now) > JOB_TTL:
                _cleanup_job(jid)


threading.Thread(target=_reaper, daemon=True).start()


def _run_job(job_id: str, cmd: list[str]) -> None:
    job = JOBS[job_id]
    job["status"] = "running"
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        job["pid"] = proc.pid
        assert proc.stdout is not None
        for line in proc.stdout:
            job["log"].put(line.rstrip("\n"))
        proc.wait()
        job["returncode"] = proc.returncode
        job["status"] = "done" if proc.returncode == 0 else "error"
    except Exception as exc:  # noqa: BLE001
        job["log"].put(f"[web_ui] job crashed: {exc}")
        job["status"] = "error"
        job["returncode"] = -1
    finally:
        workdir = Path(job["workdir"])
        job["files"] = sorted(p.name for p in workdir.glob("*.csv"))
        job["log"].put(None)  # sentinel


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>RPM Dead Link Checker</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root {
    --rpm-navy: #0f2a5c;
    --rpm-navy-dark: #071a3d;
    --rpm-blue: #1e5aa8;
    --rpm-blue-light: #2f7fd1;
    --rpm-orange: #e87722;
    --rpm-orange-dark: #b85a12;
    --rpm-gray: #f2f4f8;
    --rpm-border: #d1d7e0;
    --rpm-text: #14213d;
    --rpm-muted: #64748b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, "Segoe UI", Roboto, sans-serif;
    background: var(--rpm-gray);
    color: var(--rpm-text);
  }
  header {
    background: linear-gradient(120deg, #ffffff 0%, #ffffff 34%, var(--rpm-orange) 34%, var(--rpm-orange) 35.2%, var(--rpm-navy) 35.2%, var(--rpm-blue) 100%);
    color: white;
    padding: 22px 28px;
    display: flex;
    align-items: center;
    gap: 22px;
    min-height: 96px;
    box-shadow: 0 2px 6px rgba(0,0,0,0.08);
  }
  /* Vintage-inspired oval logo mark, nodding to the classic RPM paint-can badge */
  header .logo {
    width: 96px; height: 52px;
    border: 3px solid var(--rpm-navy);
    border-radius: 50%;
    background: #ffffff;
    color: var(--rpm-navy);
    font-family: "Arial Black", "Impact", sans-serif;
    font-weight: 900;
    font-size: 24px;
    letter-spacing: 2px;
    display: flex; align-items: center; justify-content: center;
    box-shadow: inset 0 0 0 2px #ffffff, 0 2px 4px rgba(0,0,0,0.15);
    flex-shrink: 0;
  }
  header .titleblock { margin-left: auto; text-align: right; padding-right: 4px; }
  header h1 {
    margin: 0;
    font-size: 22px;
    font-weight: 700;
    letter-spacing: 0.3px;
  }
  header .sub { font-size: 13px; opacity: 0.9; margin-top: 2px; }
  main {
    max-width: 1100px;
    margin: 24px auto;
    padding: 0 20px;
    display: grid;
    grid-template-columns: 1fr 1.4fr;
    gap: 20px;
  }
  @media (max-width: 900px) { main { grid-template-columns: 1fr; } }
  .card {
    background: white;
    border: 1px solid var(--rpm-border);
    border-radius: 8px;
    padding: 20px;
    box-shadow: 0 1px 2px rgba(0,0,0,0.04);
  }
  .card h2 {
    margin: 0 0 14px;
    font-size: 15px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: var(--rpm-navy);
    border-bottom: 2px solid var(--rpm-orange);
    padding-bottom: 8px;
    display: inline-block;
  }
  label {
    display: block;
    font-size: 12px;
    font-weight: 600;
    color: var(--rpm-muted);
    text-transform: uppercase;
    letter-spacing: 0.4px;
    margin: 12px 0 4px;
  }
  input[type=text], input[type=number], textarea {
    width: 100%;
    padding: 8px 10px;
    border: 1px solid var(--rpm-border);
    border-radius: 4px;
    font-size: 14px;
    font-family: inherit;
    background: white;
  }
  input:focus, textarea:focus {
    outline: none;
    border-color: var(--rpm-blue);
    box-shadow: 0 0 0 3px rgba(30,90,168,0.15);
  }
  textarea { min-height: 90px; resize: vertical; font-family: Consolas, monospace; }
  .row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .hint { font-size: 11px; color: var(--rpm-muted); margin-top: 4px; }
  button {
    margin-top: 18px;
    background: var(--rpm-navy);
    color: white;
    border: none;
    border-bottom: 3px solid var(--rpm-orange);
    padding: 11px 26px;
    font-size: 14px;
    font-weight: 700;
    letter-spacing: 1px;
    text-transform: uppercase;
    border-radius: 3px;
    cursor: pointer;
    transition: background 0.15s, transform 0.05s;
  }
  button:hover:not(:disabled) { background: var(--rpm-blue); }
  button:active:not(:disabled) { transform: translateY(1px); }
  button:disabled { background: #999; border-bottom-color: #777; cursor: not-allowed; }
  #log {
    background: #0d1117;
    color: #c9d1d9;
    font-family: Consolas, "Courier New", monospace;
    font-size: 12px;
    padding: 14px;
    border-radius: 6px;
    height: 380px;
    overflow-y: auto;
    white-space: pre-wrap;
    word-break: break-all;
  }
  .status {
    display: inline-block;
    padding: 3px 10px;
    border-radius: 12px;
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    background: #e5e7eb;
    color: #374151;
    margin-left: 8px;
  }
  .status.running { background: #fef3c7; color: #92400e; }
  .status.done { background: #d1fae5; color: #065f46; }
  .status.error { background: #fee2e2; color: #991b1b; }
  .download-btn {
    display: inline-block;
    background: var(--rpm-navy);
    color: #fff;
    text-decoration: none;
    padding: 10px 22px;
    font-size: 13px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 1px;
    border-radius: 3px;
    border-bottom: 3px solid var(--rpm-orange);
  }
  .download-btn:hover { background: var(--rpm-blue); }
  .files { margin-top: 16px; }
  .files a {
    display: block;
    padding: 6px 10px;
    color: var(--rpm-navy);
    text-decoration: none;
    border-bottom: 1px solid var(--rpm-gray);
    font-size: 13px;
  }
  .files a:hover { background: var(--rpm-gray); }
  details.advanced {
    margin: 8px 0 18px;
    border: 1px solid var(--rpm-gray);
    border-radius: 4px;
    background: #fafafa;
  }
  details.advanced > summary {
    cursor: pointer;
    padding: 10px 14px;
    font-size: 12px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: var(--rpm-navy);
    list-style: none;
    user-select: none;
  }
  details.advanced > summary::-webkit-details-marker { display: none; }
  details.advanced > summary::before {
    content: '▸';
    display: inline-block;
    margin-right: 8px;
    transition: transform 0.15s;
    color: var(--rpm-orange);
  }
  details.advanced[open] > summary::before { transform: rotate(90deg); }
  details.advanced[open] > summary { border-bottom: 1px solid var(--rpm-gray); }
  details.advanced > .row { padding: 14px; }
  footer {
    text-align: center;
    font-size: 12px;
    color: var(--rpm-muted);
    padding: 20px;
  }
</style>
</head>
<body>
<header>
  <div class="logo">RPM</div>
  <div>
    <h1>Dead Link Checker</h1>
    <div class="sub">Crawl a site and report broken links</div>
  </div>
  <div class="titleblock">
    <div style="font-size:11px;letter-spacing:2px;opacity:0.85;">RPM</div>
    <div style="font-size:10px;letter-spacing:1.5px;opacity:0.75;">INTERNAL TOOL</div>
  </div>
</header>

<main>
  <section class="card">
    <h2>Scan Settings</h2>
    <form id="scan-form">
      <label for="domains">Domains</label>
      <textarea id="domains" name="domains" placeholder="www.example.com&#10;www.another.com" required>www.rpminc.com</textarea>
      <div class="hint">One domain per line. Omit http:// prefix.</div>

      <details class="advanced">
        <summary>Advanced Options</summary>
        <div class="row">
          <div>
            <label for="max_depth">Max Depth</label>
            <input type="number" id="max_depth" name="max_depth" value="5" min="1" max="20">
          </div>
          <div>
            <label for="max_total">Max Total Links</label>
            <input type="number" id="max_total" name="max_total" value="1000" min="10">
          </div>
          <div>
            <label for="workers">Workers</label>
            <input type="number" id="workers" name="workers" value="8" min="1" max="64">
          </div>
          <div>
            <label for="timeout">Timeout (sec)</label>
            <input type="number" id="timeout" name="timeout" value="10" min="1" max="120">
          </div>
          <div>
            <label for="max_homepage_links">Max Homepage Links</label>
            <input type="number" id="max_homepage_links" name="max_homepage_links" value="200" min="1">
          </div>
          <div>
            <label for="max_pages_per_depth">Max Pages / Depth</label>
            <input type="number" id="max_pages_per_depth" name="max_pages_per_depth" value="100" min="0">
          </div>
        </div>
      </details>

      <button type="submit" id="run-btn">Run Scan</button>
    </form>
  </section>

  <section class="card">
    <h2>Output <span id="status" class="status">idle</span></h2>
    <div id="log">Awaiting scan…</div>
    <div id="download-bar" style="display:none; margin-top:16px;">
      <a id="download-link" class="download-btn" href="#">Download Results (.zip)</a>
      <div class="hint" style="margin-top:8px;">Files are deleted from the server after download.</div>
    </div>
  </section>
</main>

<footer>RPM Internal Tool &middot; Dead Link Checker UI</footer>

<script>
const form = document.getElementById('scan-form');
const runBtn = document.getElementById('run-btn');
const logEl = document.getElementById('log');
const statusEl = document.getElementById('status');
const downloadBar = document.getElementById('download-bar');
const downloadLink = document.getElementById('download-link');

let currentJob = null;

function setStatus(s) {
  statusEl.textContent = s;
  statusEl.className = 'status ' + s;
}

function appendLog(line) {
  const atBottom = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 20;
  logEl.textContent += line + '\n';
  if (atBottom) logEl.scrollTop = logEl.scrollHeight;
}

// Discard the server-side temp dir if user leaves without downloading.
window.addEventListener('beforeunload', () => {
  if (currentJob) {
    navigator.sendBeacon('/api/discard/' + currentJob);
  }
});

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const fd = new FormData(form);
  const payload = Object.fromEntries(fd.entries());
  runBtn.disabled = true;
  logEl.textContent = '';
  downloadBar.style.display = 'none';
  setStatus('running');

  const r = await fetch('/api/run', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  const {job_id} = await r.json();
  currentJob = job_id;

  const es = new EventSource(`/api/stream/${job_id}`);
  es.onmessage = (ev) => {
    if (ev.data === '__END__') {
      es.close();
      runBtn.disabled = false;
      fetch(`/api/status/${job_id}`).then(r => r.json()).then(s => {
        setStatus(s.status);
        if (s.files && s.files.length) {
          downloadLink.href = `/api/download/${job_id}`;
          downloadLink.textContent = `Download Results (.zip) — ${s.files.length} file${s.files.length === 1 ? '' : 's'}`;
          downloadBar.style.display = 'block';
          // Once user clicks download the server wipes the job; clear our ref
          // so beforeunload doesn't try to discard again.
          downloadLink.addEventListener('click', () => { currentJob = null; }, {once: true});
        } else {
          currentJob = null;
        }
      });
      return;
    }
    appendLog(ev.data);
  };
  es.onerror = () => {
    es.close();
    runBtn.disabled = false;
  };
});
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@app.post("/api/run")
def api_run():
    data = request.get_json(force=True)
    domains_raw = (data.get("domains") or "").strip()
    domains = [d.strip() for d in domains_raw.splitlines() if d.strip() and not d.strip().startswith("#")]
    if not domains:
        return jsonify({"error": "no domains provided"}), 400

    def _int(key: str, default: int) -> int:
        try:
            return int(data.get(key, default))
        except (TypeError, ValueError):
            return default

    job_id = uuid.uuid4().hex
    workdir = tempfile.mkdtemp(prefix=f"deadlink_{job_id}_")

    cmd = [
        sys.executable,
        str(ROOT / "dead_link_checker.py"),
        "--domains", *domains,
        "--output-dir", workdir,
        "--max-depth", str(_int("max_depth", 5)),
        "--max-total", str(_int("max_total", 1000)),
        "--max-homepage-links", str(_int("max_homepage_links", 200)),
        "--max-pages-per-depth", str(_int("max_pages_per_depth", 100)),
        "--workers", str(_int("workers", 8)),
        "--timeout", str(_int("timeout", 10)),
    ]

    JOBS[job_id] = {
        "status": "queued",
        "log": queue.Queue(),
        "cmd": " ".join(shlex.quote(c) for c in cmd),
        "returncode": None,
        "workdir": workdir,
        "created": time.time(),
        "files": [],
    }
    threading.Thread(target=_run_job, args=(job_id, cmd), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.get("/api/stream/<job_id>")
def api_stream(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return "unknown job", 404

    def gen():
        yield f"data: $ {job['cmd']}\n\n"
        q: queue.Queue = job["log"]
        while True:
            line = q.get()
            if line is None:
                yield "data: __END__\n\n"
                return
            # SSE requires each line prefixed with "data: "
            for sub in line.splitlines() or [""]:
                yield f"data: {sub}\n"
            yield "\n"

    return Response(gen(), mimetype="text/event-stream")


@app.get("/api/status/<job_id>")
def api_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "unknown job"}), 404
    return jsonify({
        "status": job["status"],
        "returncode": job.get("returncode"),
        "files": job.get("files", []),
    })


@app.get("/api/download/<job_id>")
def api_download(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return "unknown job", 404
    workdir = Path(job["workdir"])
    files = sorted(workdir.glob("*.csv"))
    if not files:
        return "no results", 404

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in files:
            zf.write(p, arcname=p.name)
    buf.seek(0)

    # Wipe the job after packaging so nothing lingers server-side.
    _cleanup_job(job_id)

    return Response(
        buf.getvalue(),
        mimetype="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="deadlink_results_{job_id[:8]}.zip"',
        },
    )


@app.post("/api/discard/<job_id>")
def api_discard(job_id: str):
    _cleanup_job(job_id)
    return jsonify({"ok": True})


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "jobs": len(JOBS)})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"RPM Dead Link Checker UI -> http://{host}:{port}")
    app.run(host=host, port=port, debug=False, threaded=True)
