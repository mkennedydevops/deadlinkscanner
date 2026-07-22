# Dead Link Scanner — Architecture & Operations Guide

**Repo:** https://github.com/mkennedydevops/deadlinkscanner
**Live URL:** https://deadlink-scanner.greenforest-c55c00fe.eastus.azurecontainerapps.io
**Owner:** mkennedy@rpminc.com
**Last verified:** 2026-07-22

This document is the single source of truth for another developer taking over the project. Read it end-to-end before touching production. Companion docs:

- [README.md](README.md) — quick-start / local dev
- [HANDOFF.md](HANDOFF.md) — access transfer checklist

---

## 1. What this app does

Crawls one or more websites, follows internal links up to a configurable depth, checks every discovered link (internal and external) with a HEAD (falling back to GET), and reports:

| Output file | Contents |
|---|---|
| `summary_<timestamp>.csv` | Per-domain totals: pages crawled, links checked, dead, timeout |
| `dead_links_<timestamp>.csv` | 4xx / 5xx / connection-failure links |
| `timeout_links_<timestamp>.csv` | Links that exceeded the timeout (reported separately — we can't confirm they're actually dead) |
| `detail_<timestamp>.csv` | Every link with status code, source page, depth, link text |

Two entry points:

1. **CLI** ([dead_link_checker.py](dead_link_checker.py)) — batch / scheduled use, writes CSVs to a directory.
2. **Web UI** ([web_ui.py](web_ui.py)) — Flask app that wraps the CLI as a subprocess, streams live log output via Server-Sent Events, and returns a `.zip` of the CSVs. Deployed to Azure Container Apps behind Entra ID auth.

---

## 2. High-level architecture

```mermaid
flowchart LR
  User["RPM user<br/>@rpminc.com"] -->|HTTPS| EntraID[Entra ID<br/>login]
  EntraID -->|auth token| CA["Azure Container App<br/>deadlink-scanner"]

  subgraph CA["Container App (single replica)"]
    GU[gunicorn<br/>1 worker × 16 threads] --> Flask[web_ui.py<br/>Flask]
    Flask -->|subprocess.Popen| CLI[dead_link_checker.py<br/>CLI]
    CLI --> Playwright[Playwright + Chromium<br/>headless]
    CLI --> Requests[requests HEAD/GET]
    CLI -->|CSVs| Temp[(OS temp dir<br/>per job)]
    Flask -->|SSE stream| Browser
    Flask -->|.zip| Browser
  end

  CLI -.crawls.-> Target[Target websites]
  CA -->|pulls image| ACR[(Azure Container Registry<br/>rpmdeadlinkacr)]
  CA -->|stdout/stderr| LA[(Log Analytics<br/>ContainerAppConsoleLogs_CL)]
```

**Key design decisions:**

- **Single replica, in-memory job registry.** `web_ui.py` stores active jobs in a per-process Python dict. Do **not** scale replicas > 1 — a job started on replica A is invisible to replica B, so status/log/download endpoints would 404 randomly. If concurrency ever matters, move state to Redis or a shared volume and add sticky sessions.
- **CLI-as-subprocess.** The web UI does not import the crawler; it shells out to `python dead_link_checker.py …`. This isolates crashes, gives clean SSE line-by-line streaming from stdout, and keeps the CLI usable standalone for scheduled batch runs.
- **Ephemeral outputs.** Each job writes to its own `tempfile.mkdtemp()` directory. Cleaned up after `.zip` download or after 1 hour (`JOB_TTL`) by a background reaper thread. Nothing is persisted server-side by design — no PII, no crawl history, no database.
- **HEAD then GET.** `check_single_link` sends HEAD first; if the server returns 405/501 or the response is suspicious, it falls back to GET. Cuts bandwidth on large crawls dramatically.
- **Per-host concurrency cap.** `_get_host_semaphore` limits simultaneous requests to any single host (`MAX_CONNECTIONS_PER_HOST=6`) so we don't get ourselves rate-limited or banned.
- **Timeouts reported separately from dead.** A timeout doesn't prove the link is broken; users can re-check them manually.

---

## 3. Code layout

```
deadlinkscanner/
├── dead_link_checker.py       # Crawler + CLI entry point (~700 LOC)
├── web_ui.py                  # Flask app; inline HTML template; SSE streaming (~570 LOC)
├── test_dead_link_checker.py  # Unit tests for the crawler
├── test_web_ui.py             # Smoke tests for the Flask app
├── requirements.txt           # playwright, requests, pandas, flask, gunicorn, pytest
├── Dockerfile                 # Based on mcr.microsoft.com/playwright/python:v1.61.0-jammy
├── .dockerignore              # Excludes tests, README, .venv, results/ from image
├── .gitignore                 # Excludes .venv, __pycache__, results/, .env, etc.
├── README.md                  # Local dev + quick-start
├── HANDOFF.md                 # Access-transfer checklist
└── ARCHITECTURE.md            # This file
```

### 3.1 `dead_link_checker.py` — key functions

| Function | Purpose |
|---|---|
| `LinkParser` | HTMLParser subclass that pulls `(href, link_text)` pairs, skipping `<script>`, `<style>`, `<template>`, `<noscript>` blocks so we don't surface phantom links from JSON-LD / analytics payloads. |
| `parse_links_from_html` | Wrapper that runs `LinkParser` and normalises the results. |
| `normalize_and_filter` | Resolves relative URLs against a base, drops `mailto:` / `tel:` / `javascript:` / fragment-only links. |
| `normalize_for_dedup` | Canonicalises URLs (lowercase host, strip trailing slash) for de-duplication. |
| `check_single_link` | HEAD-then-GET check. Handles transient status retries (408/429/502/503/504/520-524), classifies dead vs. timeout vs. alive. |
| `check_links_parallel` | ThreadPool wrapper around `check_single_link`. |
| `fetch_page_html` | Fast requests-based HTML fetch for deeper crawl levels. |
| `fetch_child_links_parallel` | ThreadPool page fetch + link extraction. |
| `load_homepage_links` / `try_load_homepage` | Uses Playwright headless Chromium to render the homepage so client-side / JS-injected links are discovered. Only the homepage gets the browser treatment; deeper pages use plain requests for speed. |
| `crawl_site` | Orchestrator per domain: homepage via Playwright → BFS expansion via requests to `--max-depth` / `--max-total` cap → parallel link checking → CSV emission. |
| `write_detail_csv` / `write_summary_csv` / `write_dead_links_csv` / `write_timeout_csv` | Output writers. Uses pandas for the detail CSV, plain `csv` module for the others. |

Tunable defaults live in the `DEFAULTS` dict at top of file. Every one is exposed as a CLI flag.

### 3.2 `web_ui.py` — HTTP endpoints

| Method + path | Purpose |
|---|---|
| `GET /` | Returns `INDEX_HTML` (inline template) — the single-page RPM-branded form. |
| `POST /api/run` | Body: `{domains, max_depth, max_total, max_homepage_links, max_pages_per_depth, workers, timeout}`. Creates a `job_id`, spawns `_run_job` in a daemon thread, returns `{job_id}`. |
| `GET /api/stream/<job_id>` | Server-Sent Events. Streams stdout lines from the subprocess as they arrive. Terminates when the crawler writes a `None` sentinel to its queue. |
| `GET /api/status/<job_id>` | JSON: `{status, returncode, files, cmd}`. `status` ∈ `queued` / `running` / `done` / `error`. |
| `GET /api/download/<job_id>` | Streams a `.zip` of every `*.csv` in the job's workdir, then calls `_cleanup_job`. |
| `POST /api/discard/<job_id>` | Cancels a job (best-effort SIGTERM) and cleans up. |
| `GET /healthz` | Returns `ok`. Used by Container Apps liveness probe. |

Background daemon threads:
- `_run_job` (per job) — runs `subprocess.Popen`, pipes stdout into `job["log"]` queue.
- `_reaper` (single) — every 5 min, deletes jobs older than `JOB_TTL` (1 hour).

---

## 4. Azure infrastructure

All resources live in **one resource group** — delete the RG to fully decommission the app.

| Resource | Name | Type | Purpose |
|---|---|---|---|
| Subscription | `RPM - AI - Test` | — | Billing scope. ID: `f3227d4b-0b55-45d2-86f1-97bc99273786` |
| Resource Group | `rpm-deadlink-rg` | — | Container for everything below. Region: **East US** |
| Container Registry | `rpmdeadlinkacr` | `Microsoft.ContainerRegistry/registries` | Stores the Docker image. SKU: **Basic**. Login server: `rpmdeadlinkacr.azurecr.io`. Admin user enabled. |
| Container Apps Environment | `deadlink-env` | `Microsoft.App/managedEnvironments` | Runtime environment. Workload profile: **Consumption**. |
| Container App | `deadlink-scanner` | `Microsoft.App/containerApps` | The running Flask/gunicorn app. |
| Log Analytics workspace | `workspace-rpmdeadlinkrgPVmU` | `Microsoft.OperationalInsights/workspaces` | Container logs land in the `ContainerAppConsoleLogs_CL` table. Attached to the env automatically. |

### 4.1 Container App runtime config

| Setting | Value | Why |
|---|---|---|
| Image | `rpmdeadlinkacr.azurecr.io/deadlink:latest` | Pulled via managed identity (AcrPull). |
| Ingress | External, target port `8000`, HTTPS only | Public URL served by Container Apps. |
| Replicas | `min=1`, `max=1` | In-memory `JOBS` registry is per-process (see §2). **Do not increase.** |
| Resources | 2 vCPU, 4 GiB RAM, 8 GiB ephemeral storage | Chromium is memory-hungry; large crawls need the headroom. |
| Identity | System-assigned managed identity, principal `9646509e-c497-44db-8dd3-efe89aed3756` | Used for ACR pull. |
| Registry auth | Secret `rpmdeadlinkacrazurecrio-rpmdeadlinkacr` (username+password) | Legacy — managed identity is preferred going forward. |
| Authentication | Microsoft Entra ID, tenant-restricted | See §5. |
| Health probe | `GET /healthz` | Wired to Flask endpoint. |
| Gunicorn | `--workers 1 --threads 16 --timeout 0` | 1 worker → shared `JOBS` dict. 16 threads → concurrent SSE streams. `--timeout 0` → long crawls aren't killed mid-run. |

---

## 5. Authentication

The Container App has **Microsoft (Entra ID)** authentication enabled and is restricted to the RPM tenant (`d35f1660-aa64-4c3d-9852-eb0873f81a5d`).

- Anyone with an `@rpminc.com` account can hit the URL, sign in, and use the tool.
- **No public/anonymous access.**
- Configured via portal: **Container App → Settings → Authentication → Microsoft**.
- Client secret is stored as Container App secret `microsoft-provider-authentication-secret`.
- App registration lives in the RPM Entra tenant. Owner: `mkennedy@rpminc.com` — must be transferred at handoff.

---

## 6. CI/CD

**There is currently no automated pipeline.** Every deploy is manual via `az acr build` + `az containerapp update`. See §7.

**Recommended follow-up for the next owner:** wire GitHub Actions in the [mkennedydevops/deadlinkscanner](https://github.com/mkennedydevops/deadlinkscanner) repo to:

1. Run `pytest` on every push/PR.
2. On merge to `main`, run `az acr build` (with a federated identity or a service principal secret) and `az containerapp update --revision-suffix <sha>`.

Until then, treat `main` as "deploys when a human runs the commands in §7".

---

## 7. Deploy an update — verified procedure

From the repo root, on a machine logged in via `az login` to the `RPM - AI - Test` subscription:

```powershell
# 1. Build & push image in the cloud (no local Docker needed)
az acr build -r rpmdeadlinkacr -t deadlink:latest .

# 2. Roll a new revision. --revision-suffix is REQUIRED because Container
#    Apps won't roll a new revision if the image reference string is
#    unchanged, even if the :latest digest is new.
az containerapp update `
  -n deadlink-scanner -g rpm-deadlink-rg `
  --image rpmdeadlinkacr.azurecr.io/deadlink:latest `
  --revision-suffix v$(Get-Date -Format 'yyyyMMddHHmm')

# 3. Verify
az containerapp revision list -n deadlink-scanner -g rpm-deadlink-rg -o table
```

The newest revision should show `Active=True`, `TrafficWeight=100`, `HealthState=Healthy`. Hard-refresh the app URL (Ctrl+F5) to see changes.

**Known footgun:** `az containerapp update --image …:latest` without `--revision-suffix` looks like it succeeds but does **not** roll a new revision (image reference string unchanged). Always add `--revision-suffix` or use a unique image tag.

---

## 8. Local development

```powershell
# Clone
git clone https://github.com/mkennedydevops/deadlinkscanner.git
cd deadlinkscanner

# Environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium

# Run CLI
python dead_link_checker.py --domains www.example.com --max-depth 3

# Run Web UI
python web_ui.py
# Then open http://127.0.0.1:5000

# Run tests
pytest
```

**Requirements:** Python 3.10+, ~500 MB free for the Chromium download.

### Test the container locally

```powershell
docker build -t deadlink .
docker run --rm -p 8000:8000 deadlink
# Open http://localhost:8000
```

---

## 9. Observability

- **Container logs:** portal → Container App → **Logs** → query the `ContainerAppConsoleLogs_CL` table.

  ```kusto
  ContainerAppConsoleLogs_CL
  | where ContainerAppName_s == "deadlink-scanner"
  | order by TimeGenerated desc
  | take 200
  ```

- **Revisions & health:** `az containerapp revision list -n deadlink-scanner -g rpm-deadlink-rg -o table`
- **Live tail:** `az containerapp logs show -n deadlink-scanner -g rpm-deadlink-rg --follow`
- **Metrics:** portal → Container App → **Metrics** (CPU, memory, replica count, requests). Useful for right-sizing.

There is no external APM (Application Insights is not wired up). Add it if the app grows beyond internal use.

---

## 10. Cost

Ballpark (East US, list prices):

| Line item | Cost |
|---|---|
| Container App (Consumption, `min=1` @ 2 vCPU / 4 GiB, idle 24/7) | ~$60–$90 / month |
| Container Registry (Basic) | ~$5 / month flat |
| Log Analytics (low traffic) | < $5 / month |
| Bandwidth | negligible |
| **Total as configured** | **~$70–$100 / month** |

**Cost lever:** set `min-replicas=0` → idle cost drops to ~$10/month, at the price of a ~30–60s cold-start delay on the first request after idle. Worth it if usage is bursty (weekly/monthly scans rather than daily).

---

## 11. Access required for the new project owner

All scoped to the **RPM - AI - Test** subscription, `rpm-deadlink-rg` resource group unless noted.

### Azure RBAC (grant at RG level)

| Role | Why |
|---|---|
| **Contributor** | Update the Container App, restart revisions, edit secrets, edit auth config. |
| **AcrPush** (on `rpmdeadlinkacr`) | Push new image versions via `az acr build`. |
| **AcrPull** (on `rpmdeadlinkacr`) | Already granted to the Container App's managed identity — no user action needed. |
| **Log Analytics Reader** (or Contributor) | View container logs / run queries in the workspace. |

Grant via: **Resource Group → Access control (IAM) → Add role assignment**.

### Entra ID (tenant-level)

| Permission | Why |
|---|---|
| **Owner** on the app registration used for Container App auth | Rotate the client secret, manage redirect URIs. Currently owned by `mkennedy@rpminc.com`. Transfer via: **Entra ID → App registrations → (this app) → Owners → Add**. |

### GitHub

- Access to [mkennedydevops/deadlinkscanner](https://github.com/mkennedydevops/deadlinkscanner) — add the new owner as a repo collaborator with **Admin** rights (so they can add secrets when CI is wired up).

---

## 12. Handoff checklist

- [ ] Grant new owner **Contributor** on `rpm-deadlink-rg`
- [ ] Grant new owner **AcrPush** on `rpmdeadlinkacr`
- [ ] Add new owner to the Entra app registration used for Container App auth
- [ ] Add new owner as **Admin** on the GitHub repo
- [ ] Share this ARCHITECTURE.md + HANDOFF.md
- [ ] Walk the new owner through one end-to-end deploy using §7
- [ ] Confirm new owner can view logs (§9 Kusto query)
- [ ] Decide if `min-replicas` should stay at 1 (fast, ~$70/mo) or drop to 0 (cheap, cold-start delay)
- [ ] Remove `mkennedy@rpminc.com` from role assignments once new owner is verified working

---

## 13. Operational gotchas (read before making changes)

1. **In-memory job registry.** Never scale `deadlink-scanner` beyond 1 replica without first moving `JOBS` out of `web_ui.py`. Multi-replica will silently break status/log/download for any user routed to a replica that didn't start their job.
2. **`--revision-suffix` is mandatory.** Container Apps compares the image reference string, not the digest. Deploying `:latest` without a new suffix is a no-op.
3. **Playwright base image is heavy** (~1.5 GB). Rebuilds take ~1.5 min in ACR; layer caching is not preserved between `az acr build` runs by default. Budget accordingly.
4. **Gunicorn `--timeout 0`.** Required — a 45-minute crawl would otherwise be killed. Do not "helpfully" set a timeout.
5. **Depth/limit guard rails.** UI defaults (Max Depth 5, Max Total 1000) prevent runaway crawls. Advanced Options is collapsed by default so non-technical users don't blow past them. Keep it that way.
6. **`requests` uses `verify=False`.** The urllib3 warning is silenced at import. This is intentional (internal RPM sites sometimes have expired/self-signed certs); do not change it without a discussion.
7. **`az resource list -g rpm-deadlink-rg` currently fails for `mkennedy@rpminc.com`** with an AuthorizationFailed error even though targeted commands work. The new owner should be granted at least **Reader** on the RG (Contributor covers this) so they can enumerate resources.
8. **No PII / no persistence by design.** Do not add a database or long-term result storage without a security review — the app is authorised as a stateless internal utility.

---

## 14. Roadmap suggestions

Not scoped, but obvious next steps for the new owner:

- Wire GitHub Actions CI/CD (see §6).
- Add Application Insights for real request-level telemetry.
- Move `JOBS` to Redis + enable `min-replicas>1` if concurrent users become a problem.
- Add a scheduled crawl mode (Container App Job on a cron) that emails a report to a distribution list.
- Replace inline HTML template in `web_ui.py` with proper Jinja templates if the UI grows.
