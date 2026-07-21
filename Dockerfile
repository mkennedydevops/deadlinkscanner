# Base image ships Chromium and all Linux system libs Playwright needs.
FROM mcr.microsoft.com/playwright/python:v1.61.0-jammy

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY dead_link_checker.py web_ui.py ./

EXPOSE 8000

# Single worker: JOBS registry is in-memory and per-process.
# Threads handle concurrent SSE streams. --timeout 0 disables worker timeout
# so long crawls aren't killed mid-run.
CMD ["gunicorn", \
     "--workers", "1", \
     "--threads", "16", \
     "--bind", "0.0.0.0:8000", \
     "--timeout", "0", \
     "--access-logfile", "-", \
     "web_ui:app"]
