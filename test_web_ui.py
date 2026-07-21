"""Smoke tests for the web UI. Covers input validation, job lifecycle,
temp-dir cleanup, and zip download. Uses a stub CLI so tests are fast
and don't hit the network."""

import os
import subprocess
import time
import zipfile
from io import BytesIO
from unittest.mock import patch

import pytest

import web_ui


@pytest.fixture
def client():
    web_ui.app.config["TESTING"] = True
    with web_ui.app.test_client() as c:
        yield c
    # Clean up any jobs left behind by a test.
    for jid in list(web_ui.JOBS):
        web_ui._cleanup_job(jid)


def _fake_popen(workdir_from_cmd):
    """Return a Popen stub that writes two CSV files into --output-dir
    and streams a couple of log lines."""
    class _Proc:
        def __init__(self, cmd, **kwargs):
            out_dir = cmd[cmd.index("--output-dir") + 1]
            os.makedirs(out_dir, exist_ok=True)
            for name in ("summary_test.csv", "dead_links_test.csv"):
                with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
                    f.write("col1,col2\na,b\n")
            self.stdout = iter(["starting scan\n", "done\n"])
            self.pid = 1234
        def wait(self): return 0
        @property
        def returncode(self): return 0
    return _Proc


def _wait_for_status(client, job_id, target, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/api/status/{job_id}").get_json()
        if resp["status"] == target:
            return resp
        time.sleep(0.05)
    pytest.fail(f"job {job_id} did not reach status={target}")


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_index_renders(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Dead Link Checker" in resp.data


def test_run_requires_domains(client):
    resp = client.post("/api/run", json={"domains": "   "})
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_run_ignores_comments_and_blank_lines(client):
    with patch.object(subprocess, "Popen", side_effect=_fake_popen(None)):
        resp = client.post("/api/run", json={
            "domains": "# a comment\n\nwww.example.com\n",
        })
    assert resp.status_code == 200
    job_id = resp.get_json()["job_id"]
    _wait_for_status(client, job_id, "done")
    assert "www.example.com" in web_ui.JOBS[job_id]["cmd"]
    assert "# a comment" not in web_ui.JOBS[job_id]["cmd"]


def test_full_job_lifecycle_and_download(client):
    with patch.object(subprocess, "Popen", side_effect=_fake_popen(None)):
        resp = client.post("/api/run", json={"domains": "www.example.com"})
    job_id = resp.get_json()["job_id"]

    status = _wait_for_status(client, job_id, "done")
    assert set(status["files"]) == {"summary_test.csv", "dead_links_test.csv"}

    workdir = web_ui.JOBS[job_id]["workdir"]
    assert os.path.isdir(workdir)

    # Download the zip.
    resp = client.get(f"/api/download/{job_id}")
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    with zipfile.ZipFile(BytesIO(resp.data)) as zf:
        names = set(zf.namelist())
    assert names == {"summary_test.csv", "dead_links_test.csv"}

    # After download the job + temp dir are gone.
    assert job_id not in web_ui.JOBS
    assert not os.path.isdir(workdir)


def test_discard_removes_workdir(client):
    with patch.object(subprocess, "Popen", side_effect=_fake_popen(None)):
        resp = client.post("/api/run", json={"domains": "www.example.com"})
    job_id = resp.get_json()["job_id"]
    _wait_for_status(client, job_id, "done")
    workdir = web_ui.JOBS[job_id]["workdir"]

    resp = client.post(f"/api/discard/{job_id}")
    assert resp.status_code == 200
    assert job_id not in web_ui.JOBS
    assert not os.path.isdir(workdir)


def test_download_unknown_job(client):
    assert client.get("/api/download/nope").status_code == 404


def test_status_unknown_job(client):
    assert client.get("/api/status/nope").status_code == 404
