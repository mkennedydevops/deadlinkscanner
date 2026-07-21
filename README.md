# Dead Link Checker

Crawls a website and reports broken links. Ships with a CLI and a small Flask web UI.

## Local setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
```

## CLI

```powershell
python dead_link_checker.py --domains www.example.com
python dead_link_checker.py --domains www.example.com --max-depth 8 --max-total 2500 --workers 16
python dead_link_checker.py domains.txt --output-dir ./results
```

CSVs land in `--output-dir` (default `./results`): `summary_*`, `dead_links_*`, `timeout_links_*`, `detail_*`.

Common flags: `--max-depth` (5), `--max-total` (1000), `--workers` (8), `--timeout` (10s), `--max-homepage-links` (200), `--max-pages-per-depth` (100).

## Web UI

```powershell
python web_ui.py
```

Open http://127.0.0.1:5000. Fill in the form, hit **Run Scan**, watch live output, then click **Download Results (.zip)**. Each run uses an OS temp directory that is deleted after download (or after 1 hour, whichever comes first). Nothing is persisted on the server.

## Tests

```powershell
pytest
```

## Docker

```powershell
docker build -t deadlink .
docker run --rm -p 8000:8000 deadlink
```

Opens on http://localhost:8000. Image is based on `mcr.microsoft.com/playwright/python`, so Chromium and its Linux deps are already there.

## Deploy to Azure Container Apps (cheapest option)

Scale-to-zero, pay only for the seconds you're crawling.

```powershell
az login
az group create -n rpm-deadlink-rg -l eastus
az acr create -g rpm-deadlink-rg -n rpmdeadlinkacr --sku Basic
az acr build -r rpmdeadlinkacr -t deadlink:latest .

az containerapp env create -n deadlink-env -g rpm-deadlink-rg -l eastus
az containerapp create `
  -n deadlink -g rpm-deadlink-rg `
  --environment deadlink-env `
  --image rpmdeadlinkacr.azurecr.io/deadlink:latest `
  --ingress external --target-port 8000 `
  --min-replicas 0 --max-replicas 1 `
  --cpu 1 --memory 2Gi `
  --registry-server rpmdeadlinkacr.azurecr.io
```

Then in the portal: **Container App → Authentication → Add Microsoft (Entra ID)** and restrict to your tenant. Users then hit the app's URL, sign in with their RPM account, and use the tool.

## Project layout

```
dead_link_checker.py       # crawler + CLI
web_ui.py                  # Flask UI, wraps the CLI as a subprocess
test_dead_link_checker.py  # crawler unit tests
test_web_ui.py             # web UI smoke tests
requirements.txt
Dockerfile
```
