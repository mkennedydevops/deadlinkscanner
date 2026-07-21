# Dead Link Checker — Handoff Document

Last verified: 2026-07-20 by mkennedy@rpminc.com

---

## 1. What this tool does

Crawls one or more websites, follows internal links up to a configurable depth, checks every discovered link (internal and external) with a HEAD/GET, and reports:

- `summary_*.csv` — per-domain counts
- `dead_links_*.csv` — 4xx / 5xx / connection failures
- `timeout_links_*.csv` — links that exceeded the timeout
- `detail_*.csv` — every link with status code, source page, depth

Two entry points:

- **CLI** — `python dead_link_checker.py --domains www.example.com` (batch/scheduled use)
- **Web UI** — Flask app at `web_ui.py`. Wraps the CLI as a subprocess, streams live output over SSE, and returns a `.zip` of the CSVs.

Uses **Playwright + Chromium** (headless) to render JS pages so client-side links are discovered. Requests library used for the actual link status checks.

---

## 2. Azure resources

All resources live in **one resource group**. Delete the RG to fully decommission.

| Resource | Name | Type | Purpose |
|---|---|---|---|
| Subscription | `RPM - AI - Test` | — | Billing scope. ID: `f3227d4b-0b55-45d2-86f1-97bc99273786` |
| Resource Group | `rpm-deadlink-rg` | — | Container for everything below. Region: East US |
| Container Registry | `rpmdeadlinkacr` | `Microsoft.ContainerRegistry/registries` | Stores the Docker image. SKU: Basic. Login server: `rpmdeadlinkacr.azurecr.io`. Admin user enabled. |
| Container Apps Environment | `deadlink-env` | `Microsoft.App/managedEnvironments` | Runtime environment. Workload profile: Consumption. |
| Container App | `deadlink-scanner` | `Microsoft.App/containerApps` | The running Flask/gunicorn app. |
| Log Analytics workspace | `workspace-rpmdeadlinkrgPVmU` | `Microsoft.OperationalInsights/workspaces` | Container logs land here. Attached to the env automatically. |

**Public URL:** https://deadlink-scanner.greenforest-c55c00fe.eastus.azurecontainerapps.io

**Container App runtime config (current):**
- Image: `rpmdeadlinkacr.azurecr.io/deadlink:latest`
- Ingress: external, target port `8000`, HTTPS only
- Replicas: min 1, max 1 (single-worker in-memory job registry — do not scale out)
- Resources: 2 vCPU, 4 GiB memory, 8 GiB ephemeral storage
- Identity: System-assigned managed identity (principal `9646509e-c497-44db-8dd3-efe89aed3756`)
- Registry auth: username/password stored as secret `rpmdeadlinkacrazurecrio-rpmdeadlinkacr`
- Authentication: Microsoft Entra ID (see §4)

---

## 3. Estimated cost

Ballpark (East US, list prices):
- **Container App (Consumption plan)** — pays per vCPU-second + GiB-second while running. With `min-replicas=1` at 2 vCPU / 4 GiB, expect roughly **$60–$90/month** if left idle 24/7. If you can tolerate a cold-start delay, drop `min-replicas` to 0 to make idle cost near zero.
- **Container Registry (Basic)** — ~$5/month flat.
- **Log Analytics** — pay-per-GiB ingested. Low traffic, expect < $5/month.
- **Bandwidth** — negligible for this workload.

**Total: ~$70–$100/month as configured.** Drop to ~$10/month by setting `min-replicas=0`.

---

## 4. Authentication / who can use the app

The Container App has **Microsoft (Entra ID) authentication** enabled and is restricted to the RPM tenant (`d35f1660-aa64-4c3d-9852-eb0873f81a5d`). Anyone with an `@rpminc.com` account can hit the URL, sign in, and use the tool. No public/anonymous access.

- Configured via portal: **Container App → Settings → Authentication → Microsoft**
- Client secret is stored as Container App secret `microsoft-provider-authentication-secret`
- App registration lives in the RPM Entra tenant. Owner: mkennedy@rpminc.com (needs transferring — see §7).

---

## 5. Access required for the new project owner

The new owner needs the following in the **RPM - AI - Test** subscription, all scoped to the `rpm-deadlink-rg` resource group unless noted:

### Azure RBAC roles (grant at the RG level)
| Role | Why |
|---|---|
| **Contributor** | Update the Container App, restart revisions, edit secrets, edit auth config. |
| **AcrPush** (on `rpmdeadlinkacr`) | Push new image versions via `az acr build`. |
| **AcrPull** (on `rpmdeadlinkacr`) | Already granted to the Container App's managed identity — no user action needed. |
| **Log Analytics Reader** (or Contributor) | View container logs / queries in the workspace. |

Grant via: **Resource Group → Access control (IAM) → Add role assignment**.

> Note: `az resource list -g rpm-deadlink-rg` currently fails for mkennedy@rpminc.com with an AuthorizationFailed error even though targeted commands work. The new owner should be granted at least **Reader** on the RG (Contributor covers this) so they can enumerate resources.

### Entra ID (tenant-level)
| Permission | Why |
|---|---|
| **Owner** on the app registration used for Container App auth | So they can rotate the client secret and manage redirect URIs. Currently owned by mkennedy@rpminc.com. Transfer via: **Entra ID → App registrations → (this app) → Owners → Add**. |

### Repo / code
- Access to this workspace / repo (currently local at `C:\Users\MichaelKennedy\AI_Task_Force\Developement\deadlink_tool`). **Not yet in a shared git remote — recommend pushing to Azure DevOps or GitHub Enterprise before handoff.**
- Local dev requirements: Python 3.10+, ability to install Playwright + Chromium, `az` CLI, optionally Docker Desktop (not required — `az acr build` builds in the cloud).

---

## 6. How to deploy an update (verified working procedure)

From the repo root, on a machine logged in via `az login` to the `RPM - AI - Test` subscription:

```powershell
# 1. Build & push image in the cloud (no local Docker needed)
az acr build -r rpmdeadlinkacr -t deadlink:latest .

# 2. Roll a new revision. --revision-suffix is REQUIRED because
#    Container Apps won't roll a new revision if the image reference
#    string is unchanged, even if the :latest digest is new.
az containerapp update `
  -n deadlink-scanner -g rpm-deadlink-rg `
  --image rpmdeadlinkacr.azurecr.io/deadlink:latest `
  --revision-suffix v$(Get-Date -Format 'yyyyMMddHHmm')

# 3. Verify
az containerapp revision list -n deadlink-scanner -g rpm-deadlink-rg -o table
```

The newest revision should show `Active=True`, `TrafficWeight=100`, `HealthState=Healthy`. Hard-refresh the app URL (Ctrl+F5) to see changes.

**Known footgun:** `az containerapp update --image …:latest` without `--revision-suffix` looks like it succeeds but does NOT roll a new revision (image reference string unchanged). Always add `--revision-suffix` or use a unique image tag.

---

## 7. Handoff checklist

- [ ] Grant new owner **Contributor** on `rpm-deadlink-rg`
- [ ] Grant new owner **AcrPush** on `rpmdeadlinkacr`
- [ ] Add new owner to the Entra app registration used for Container App auth
- [ ] Push repo to a shared git remote (GitHub Enterprise / Azure DevOps) and grant access
- [ ] Share this HANDOFF.md
- [ ] Walk the new owner through one end-to-end deploy using §6
- [ ] Confirm new owner can view logs: **Container App → Logs → `ContainerAppConsoleLogs_CL`**
- [ ] Decide if `min-replicas` should stay at 1 (fast, ~$70/mo) or drop to 0 (cheap, cold-start delay)
- [ ] Remove mkennedy@rpminc.com from role assignments once new owner is verified working

---

## 8. Project layout

```
dead_link_checker.py       # crawler + CLI entry point
web_ui.py                  # Flask app; renders inline HTML template, streams SSE, wraps CLI as subprocess
test_dead_link_checker.py  # crawler unit tests
test_web_ui.py             # web UI smoke tests
requirements.txt           # playwright, requests, pandas, flask, gunicorn, pytest
Dockerfile                 # based on mcr.microsoft.com/playwright/python:v1.61.0-jammy
README.md                  # local dev / CLI usage
HANDOFF.md                 # this file
```

Run tests locally with `pytest`.

---

## 9. Operational notes / gotchas

- **In-memory job registry.** `web_ui.py` stores jobs in a process-local dict with a 1-hour TTL. Do not scale replicas > 1 — jobs would be invisible across replicas. If multi-user concurrency ever becomes an issue, either add sticky sessions or move state to Redis / a shared volume.
- **Temp files are ephemeral.** Each run writes CSVs to an OS temp dir that is deleted after download or after 1 hour. Nothing is persisted server-side by design (no PII, no crawl history).
- **Playwright base image is heavy** (~1.5 GB). Rebuilds take ~1.5 min in ACR; layer caching is not preserved between `az acr build` runs by default.
- **Gunicorn config.** 1 worker × 16 threads, `--timeout 0` (long crawls would otherwise be killed). See Dockerfile CMD.
- **Depth/limits guard rails.** Defaults in the UI (Max Depth 5, Max Total 1000) prevent runaway crawls. Advanced Options is now collapsed by default (as of 2026-07-20) so non-technical users don't fiddle with them.
