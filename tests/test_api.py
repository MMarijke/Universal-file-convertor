from __future__ import annotations

import io
import json
import stat
import types
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from conftest import wait_for
from fileconv.api import create_app


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def submit(client, path, target, options=None, headers=None, **form):
    data = {"target": target, **form}
    if options is not None:
        data["options"] = json.dumps(options)
    with open(path, "rb") as fh:
        return client.post("/v1/tasks", files={"file": (path.name, fh)}, data=data, headers=headers or {})


class TestHappyPath:
    def test_csv_to_json_end_to_end(self, client, csv_file):
        r = submit(client, csv_file, "json")
        assert r.status_code == 202
        task = r.json()
        assert r.headers["location"] == f"/v1/tasks/{task['id']}"
        assert task["source"] == "csv" and task["target"] == "json" and len(task["id"]) == 32
        done = wait_for(client, task["id"])
        assert done["state"] == "succeeded" and done["result"]["filename"] == "people.json"
        res = client.get(done["result"]["url"])
        assert res.status_code == 200 and res.headers["content-type"].startswith("application/json")
        assert "attachment" in res.headers["content-disposition"]
        assert res.json()[0]["name"] == "Ann"

    def test_image_with_options(self, client, make_image):
        done = wait_for(client, submit(client, make_image(), "jpg", {"quality": 50, "max_dimension": 100}).json()["id"])
        assert done["state"] == "succeeded"
        im = Image.open(io.BytesIO(client.get(done["result"]["url"]).content))
        assert im.format == "JPEG" and im.size == (100, 50)

    def test_warnings_are_reported(self, client, tmp_path):
        p = tmp_path / "legacy.csv"
        p.write_bytes("name\nCafé\n".encode("cp1252"))
        done = wait_for(client, submit(client, p, "json").json()["id"])
        assert done["state"] == "succeeded" and any("Windows-1252" in w for w in done["warnings"])

    def test_formats_and_health(self, client):
        f = client.get("/v1/formats").json()
        assert {x["id"] for x in f["formats"]} >= {"pdf", "docx", "md", "csv", "json", "png"}
        assert any(c["source"] == "csv" and c["target"] == "json" for c in f["conversions"])
        h = client.get("/v1/health").json()
        assert h["status"] == "ok" and h["auth_required"] is False

    def test_demo_page_and_security_headers(self, client):
        r = client.get("/")
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert "default-src 'self'" in r.headers["content-security-policy"]
        assert r.headers["x-content-type-options"] == "nosniff"
        assert client.get("/static/app.js").status_code == 200

    def test_openapi_is_served(self, client):
        assert "/v1/tasks" in client.get("/openapi.json").json()["paths"]


class TestSubmitValidation:
    def test_unknown_target(self, client, csv_file):
        r = submit(client, csv_file, "exe")
        assert r.status_code == 415 and r.json()["error"]["code"] == "unsupported_format"

    def test_no_conversion_path(self, client, csv_file):
        r = submit(client, csv_file, "png")
        assert r.status_code == 422 and r.json()["error"]["code"] == "no_conversion_path"

    def test_bad_option_value_and_name(self, client, csv_file):
        assert submit(client, csv_file, "json", {"indent": 99}).json()["error"]["code"] == "invalid_option"
        assert submit(client, csv_file, "json", {"nope": 1}).json()["error"]["code"] == "invalid_option"

    def test_options_must_be_json_object(self, client, csv_file):
        with open(csv_file, "rb") as fh:
            r = client.post("/v1/tasks", files={"file": ("a.csv", fh)}, data={"target": "json", "options": "[1]"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_option"

    def test_content_must_match_declared_type(self, client, tmp_path):
        p = tmp_path / "fake.pdf"
        p.write_text("not a pdf at all")
        r = submit(client, p, "md")
        assert r.status_code == 422 and r.json()["error"]["code"] == "format_mismatch"

    def test_empty_file(self, client, tmp_path):
        p = tmp_path / "e.csv"
        p.write_bytes(b"")
        assert submit(client, p, "json").json()["error"]["code"] == "empty_file"

    def test_missing_fields(self, client):
        r = client.post("/v1/tasks", data={"target": "json"})
        assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request"

    def test_rejected_uploads_leave_no_files_behind(self, client, csv_file, settings):
        from pathlib import Path

        submit(client, csv_file, "png")
        root = Path(settings.work_dir)
        leftovers = [p for p in root.rglob("*") if p.is_file()] if root.exists() else []
        assert leftovers == []

    def test_oversized_upload_is_413(self, client, tmp_path):
        p = tmp_path / "big.csv"
        p.write_bytes(b"a,b\n" * (2 * 1024 * 1024))  # 8 MB > 5 MB
        r = submit(client, p, "json")
        assert r.status_code == 413 and r.json()["error"]["code"] == "file_too_large"

    def test_oversized_chunked_body_is_413(self, client):
        def body():
            for _ in range(8):
                yield b"x" * (1024 * 1024)

        r = client.post("/v1/tasks", content=body(), headers={"content-type": "multipart/form-data; boundary=zz"})
        assert r.status_code == 413


class TestTaskLifecycle:
    def test_unknown_and_malformed_ids(self, client):
        for tid in ("0" * 32, "not-an-id"):
            r = client.get(f"/v1/tasks/{tid}")
            assert r.status_code == 404 and r.json()["error"]["code"] == "task_not_found"
        assert client.delete("/v1/tasks/" + "0" * 32).status_code == 404

    def test_failed_task_reports_error_and_has_no_result(self, client, scanned_pdf):
        done = wait_for(client, submit(client, scanned_pdf, "md").json()["id"])
        assert done["state"] == "failed" and done["error"]["code"] == "no_extractable_text"
        r = client.get(f"/v1/tasks/{done['id']}/result")
        assert r.status_code == 409 and r.json()["error"]["code"] == "task_not_ready"

    def test_password_never_echoed(self, client, encrypted_pdf):
        done = wait_for(client, submit(client, encrypted_pdf, "md", {"password": "wrong-secret"}).json()["id"])
        assert done["state"] == "failed" and done["error"]["code"] == "password_required"
        assert "wrong-secret" not in json.dumps(done)

    def test_delete_removes_task_and_files(self, client, csv_file, settings):
        done = wait_for(client, submit(client, csv_file, "json").json()["id"])
        assert client.delete(f"/v1/tasks/{done['id']}").status_code == 204
        assert client.get(f"/v1/tasks/{done['id']}").status_code == 404
        assert client.get(f"/v1/tasks/{done['id']}/result").status_code == 404


def fake_worker(tmp_path, body):
    script = tmp_path / "fake_python"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return types.SimpleNamespace(executable=str(script))


class TestWorkerFailures:
    def test_crashing_worker_is_reported(self, settings, csv_file, tmp_path, monkeypatch):
        monkeypatch.setattr("fileconv.tasks.sys", fake_worker(tmp_path, "echo boom >&2; kill -SEGV $$"))
        with TestClient(create_app(settings)) as c:
            done = wait_for(c, submit(c, csv_file, "json").json()["id"])
        assert done["state"] == "failed" and done["error"]["code"] == "worker_crashed"

    def test_hung_worker_is_killed_at_timeout(self, settings, csv_file, tmp_path, monkeypatch):
        monkeypatch.setattr("fileconv.tasks.sys", fake_worker(tmp_path, "sleep 60"))
        monkeypatch.setattr("fileconv.tasks._WORKER_GRACE_SECONDS", 0)
        with TestClient(create_app(replace(settings, conversion_timeout_seconds=1))) as c:
            done = wait_for(c, submit(c, csv_file, "json").json()["id"], timeout=20)
        assert done["state"] == "failed" and done["error"]["code"] == "timeout"

    def test_cancel_running_task(self, settings, csv_file, tmp_path, monkeypatch):
        import time

        monkeypatch.setattr("fileconv.tasks.sys", fake_worker(tmp_path, "sleep 60"))
        with TestClient(create_app(settings)) as c:
            tid = submit(c, csv_file, "json").json()["id"]
            for _ in range(50):
                if c.get(f"/v1/tasks/{tid}").json()["state"] == "running":
                    break
                time.sleep(0.1)
            t0 = time.time()
            assert c.delete(f"/v1/tasks/{tid}").status_code == 204
            assert time.time() - t0 < 10
            assert c.get(f"/v1/tasks/{tid}").status_code == 404

    def test_huge_stderr_line_does_not_break_supervision(self, settings, csv_file, tmp_path, monkeypatch):
        body = "head -c 3000000 /dev/zero | tr '\\0' x >&2; kill -SEGV $$"
        monkeypatch.setattr("fileconv.tasks.sys", fake_worker(tmp_path, body))
        with TestClient(create_app(settings)) as c:
            done = wait_for(c, submit(c, csv_file, "json").json()["id"], timeout=30)
        assert done["state"] == "failed" and done["error"]["code"] == "worker_crashed"

    def test_queue_full_returns_429(self, settings, csv_file, tmp_path, monkeypatch):
        monkeypatch.setattr("fileconv.tasks.sys", fake_worker(tmp_path, "sleep 30"))
        with TestClient(create_app(replace(settings, max_pending_tasks=2, max_concurrency=1))) as c:
            ids = [submit(c, csv_file, "json") for _ in range(2)]
            assert all(r.status_code == 202 for r in ids)
            r = submit(c, csv_file, "json")
            assert r.status_code == 429 and r.json()["error"]["code"] == "queue_full" and "retry-after" in r.headers
            for r in ids:  # clean up the sleepers
                c.delete(f"/v1/tasks/{r.json()['id']}")


class TestAuth:
    @pytest.fixture
    def secured(self, settings):
        with TestClient(create_app(replace(settings, api_key="s3cret"))) as c:
            yield c

    def test_requires_key(self, secured, csv_file):
        assert secured.get("/v1/formats").status_code == 401
        assert submit(secured, csv_file, "json").json()["error"]["code"] == "unauthorized"
        assert secured.get("/v1/formats", headers={"X-API-Key": "wrong"}).status_code == 401

    def test_accepts_header_or_bearer(self, secured, csv_file):
        assert secured.get("/v1/formats", headers={"X-API-Key": "s3cret"}).status_code == 200
        assert secured.get("/v1/formats", headers={"Authorization": "Bearer s3cret"}).status_code == 200
        r = submit(secured, csv_file, "json", headers={"X-API-Key": "s3cret"})
        assert r.status_code == 202
        wait_for(secured, r.json()["id"], headers={"X-API-Key": "s3cret"})  # worker is spawned without the key

    def test_health_and_ui_stay_public_and_advertise_auth(self, secured):
        assert secured.get("/").status_code == 200
        h = secured.get("/v1/health")
        assert h.status_code == 200 and h.json()["auth_required"] is True
        assert "s3cret" not in h.text


def test_cors_only_when_configured(settings):
    with TestClient(create_app(settings)) as c:
        r = c.get("/v1/health", headers={"Origin": "http://evil.example"})
        assert "access-control-allow-origin" not in r.headers
    with TestClient(create_app(replace(settings, cors_origins=("http://ok.example",)))) as c:
        r = c.get("/v1/health", headers={"Origin": "http://ok.example"})
        assert r.headers.get("access-control-allow-origin") == "http://ok.example"


def test_stored_results_are_bounded(settings, csv_file):
    with TestClient(create_app(replace(settings, max_pending_tasks=2))) as c:  # keeps at most 8 results
        ids = []
        for _ in range(12):
            r = submit(c, csv_file, "json")
            assert r.status_code == 202
            ids.append(r.json()["id"])
            wait_for(c, ids[-1])
        assert c.get("/v1/health").json()["queue"]["stored"] <= 8
        assert c.get(f"/v1/tasks/{ids[0]}").status_code == 404  # oldest evicted
        assert c.get(f"/v1/tasks/{ids[-1]}").status_code == 200
