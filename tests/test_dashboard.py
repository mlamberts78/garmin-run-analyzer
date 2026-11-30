from __future__ import annotations

import io
import json
from datetime import timedelta
from errno import EACCES
from pathlib import Path
from urllib.parse import urlencode

from conftest import START

from garmin_run_analyzer.cli import read_status
from garmin_run_analyzer.config import Config
from garmin_run_analyzer.dashboard import Dashboard, Handler, revision
from garmin_run_analyzer.garmin import Run
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.util import (
    COACHING_REQUEST_PREFIX,
    ENRICHMENT_REQUEST,
    process_lock,
    utcnow,
)


class Request:
    def __init__(self, raw: bytes):
        self.input = io.BytesIO(raw)
        self.output = bytearray()

    def settimeout(self, _: int):
        pass

    def makefile(self, _mode: str, _buffering: int):
        return self.input

    def sendall(self, data: bytes):
        self.output.extend(data)


def request(server, path, *, password=True, host="127.0.0.1:2000", body=None, origin=None):
    method = "POST" if body is not None else "GET"
    lines = [f"{method} {path} HTTP/1.0", f"Host: {host}"]
    if password:
        lines.append(f"Authorization: {server.auth.decode()}")
    if body is not None:
        body = urlencode(body)
        lines.extend(
            [
                f"Origin: {origin or 'http://' + host}",
                "Content-Type: application/x-www-form-urlencoded",
                f"Content-Length: {len(body)}",
            ]
        )
    sock = Request(("\r\n".join(lines) + "\r\n\r\n" + (body or "")).encode())
    Handler(sock, ("127.0.0.1", 12345), server)
    headers, content = sock.output.decode().split("\r\n\r\n", 1)
    return int(headers.split()[1]), headers, content


def configure(tmp_path, monkeypatch):
    monkeypatch.setattr(Dashboard, "server_bind", lambda _: None)
    monkeypatch.setattr(Dashboard, "server_activate", lambda _: None)
    secret = tmp_path / "dashboard_password"
    secret.write_text("synthetic-dashboard-password")
    secret.chmod(0o600)
    config = Config(data=tmp_path, secrets=tmp_path)
    return Dashboard(("127.0.0.1", 0), config, lambda: {**read_status(config), "worker": "healthy"})


def test_dashboard_run_details_and_download(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        assert request(server, "/", password=False)[0] == 401
        assert request(server, "/", host="invalid/host")[0] == 400
        assert request(server, "/", host="marc-rocky:2000", password=False)[0] == 401
        assert request(server, "/", host="192.168.1.20:2000")[0] == 200
        assert "Bootstrap required" in request(server, "/")[2]
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp(), False)
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending(START.timestamp())
        status, headers, overview = request(server, "/")
        assert status == 200 and "Cache-Control: no-store" in headers
        assert "Healthy" in overview and f"/runs/{run.id}" in overview
        detail = request(server, f"/runs/{run.id}")[2]
        assert "Measurements" in detail and "Time series" in detail and "Distance" in detail
        status, headers, data = request(server, f"/runs/{run.id}.json")
        assert status == 200 and "attachment" in headers and json.loads(data) == sample
        assert request(server, "/runs/9999999999999999999")[0] == 404
        assert request(server, "/runs/999")[0] == 404
        assert request(server, "/dashboard.css")[0] == 200


def test_prompt_auth_origin_save_stale_edit_and_escaping(tmp_path, monkeypatch):
    with configure(tmp_path, monkeypatch) as server:
        initial = server.default_prompt
        _, headers, page = request(server, "/prompt")
        assert "Referrer-Policy: same-origin" in headers
        assert "Je bent mijn hardloopcoach" in page
        value = "Focus on recovery. </textarea><script>alert(1)</script>"
        form = {"csrf": server.csrf, "revision": revision(initial), "prompt": value}
        assert request(server, "/prompt", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/prompt", body={**form, "csrf": "incorrect"})[0] == 403
        assert request(server, "/prompt", password=False, body=form)[0] == 401
        assert not server.prompt_path.exists()
        code, headers, _ = request(server, "/prompt", host="marc-rocky:2000", body=form)
        assert code == 303 and "Location: /prompt?saved=1" in headers
        status, _, conflict = request(server, "/prompt", body={**form, "prompt": "Keep this draft"})
        assert status == 409 and "Keep this draft" in conflict
        assert server.prompt_path.read_text() == value + "\n"
    with configure(tmp_path, monkeypatch) as server:
        saved = request(server, "/prompt?saved=1")[2]
        assert "Prompt saved" in saved and "&lt;script&gt;" in saved and "<script>" not in saved
        assert request(server, "/prompt.txt")[2] == value + "\n"
        assert request(server, "/prompt-example.txt")[2] == server.default_prompt


def test_dashboard_queues_summary_details_without_hiding_run(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    sample["partial"] = True
    sample["warnings"].append("bootstrap_summary")
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp(), False)
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending(START.timestamp())
        _, headers, page = request(server, "/")
        assert "Referrer-Policy: same-origin" in headers
        assert "Fetch run details (1)" in page and "Summary only" in page
        form = {"csrf": server.csrf}
        assert request(server, "/enrich", password=False, body=form)[0] == 401
        assert request(server, "/enrich", body=form, origin="null")[0] == 403
        assert request(server, "/enrich", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/enrich", body={"csrf": "incorrect"})[0] == 403
        with process_lock(tmp_path / ".worker.lock"):
            code, headers, _ = request(server, "/enrich", body=form)
        assert code == 303 and "Location: /?details=queued" in headers
        assert "Details queued" in request(server, "/?details=queued")[2]
        assert "Historical details requested" in request(server, "/")[2]
        assert json.loads(request(server, f"/runs/{run.id}.json")[2]) == sample
        assert "Location: /?details=queued" in request(server, "/enrich", body=form)[1]
        assert (tmp_path / ENRICHMENT_REQUEST).is_file()
        with open_store(tmp_path) as store:
            assert store.enrichable_count() == 1
        (tmp_path / ENRICHMENT_REQUEST).unlink()
        with open_store(tmp_path, write=True) as store:
            store.queue_enrichment(START.timestamp())
            with store.db:
                store.set_meta("listing_error", "garmin_http_429")
                retry = utcnow() + timedelta(hours=1)
                store.db.execute("UPDATE activities SET next_attempt=?", (retry.timestamp(),))
        assert "Historical runs awaiting details: 1" in request(server, "/")[2]
        page = request(server, f"/runs/{run.id}")[2]
        assert "Historical details queued" in page and "Next attempt after" in page
        assert "garmin_http_429" in page


def test_dashboard_exposes_safe_error_code_for_failed_request(tmp_path, monkeypatch, caplog):
    def fail(*_):
        raise PermissionError(EACCES, "private error text", "/private/path")

    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True):
            pass
        monkeypatch.setattr("garmin_run_analyzer.dashboard.atomic_write", fail)
        status, _, page = request(server, "/enrich", body={"csrf": server.csrf})
        assert status == 503 and "EACCES" in page and "EACCES" in caplog.text
        assert all(
            secret not in page + caplog.text for secret in ("private error text", "/private/path")
        )


def test_dashboard_requests_coaching_only_for_a_stored_run_in_smtp_mode(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    now = START.timestamp()
    location = f"/runs/{run.id}"
    action = f"{location}/coach"
    marker = tmp_path / f"{COACHING_REQUEST_PREFIX}{run.id}"
    with configure(tmp_path, monkeypatch) as server:
        form = {"csrf": server.csrf}
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("delivery_mode", "local")
                store.discover(run, now, False)
                store.finish(run.id, now, sample)
            store.export_pending(now)
        assert "Email is disabled in local mode" in request(server, location)[2]
        assert request(server, action, body=form)[0] == 409 and not marker.exists()
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("delivery_mode", "smtp")

        assert "Request coaching by email" in request(server, location)[2]
        assert request(server, action, password=False, body=form)[0] == 401
        assert request(server, action, body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, action, body={"csrf": "wrong"})[0] == 403
        assert request(server, "/runs/999/coach", body=form)[0] == 404
        assert request(server, "/runs/9999999999999999999/coach", body=form)[0] == 404
        assert not marker.exists()
        with process_lock(tmp_path / ".worker.lock"):
            code, headers, _ = request(server, action, body=form)
        assert code == 303 and f"Location: {location}" in headers
        assert marker.is_file() and "Coaching requested" in request(server, location)[2]
        assert read_status(server.config)["requests"]["coaching"] == 1
        with open_store(tmp_path, write=True) as store, store.db:
            assert store.run_export(run.id)["state"] is None
            store.queue(run.id, now)
            retry = utcnow() + timedelta(hours=1)
            store.db.execute(
                "UPDATE outbox SET error='smtp_connection_timeout',next_attempt=?",
                (retry.timestamp(),),
            )
        marker.unlink()
        page = request(server, location)[2]
        assert "Email queued" in page and "Next attempt after" in page
        assert "smtp_connection_timeout" in page
        assert request(server, action, body=form)[0] == 303 and not marker.exists()
        with open_store(tmp_path, write=True) as store, store.db:
            store.db.execute("UPDATE outbox SET state='failed',error='smtp_status_534'")
        page = request(server, location)[2]
        assert "smtp_status_534" in page and "Retry coaching email" in page
        with open_store(tmp_path, write=True) as store, store.db:
            store.db.execute("UPDATE outbox SET state='sent',error=NULL")
        page = request(server, location)[2]
        assert "Email accepted by the mail server" in page and "Scheduled" in page
        assert "Send coaching email again" in page and 'name="generation" value="0"' in page
        resend_marker = tmp_path / f"{COACHING_REQUEST_PREFIX}{run.id}-0"
        assert request(server, action, body=form)[0] == 303 and not resend_marker.exists()
        resend_form = {**form, "generation": "0"}
        assert request(server, action, body=resend_form, origin="http://outside.invalid")[0] == 403
        assert not resend_marker.exists()
        assert request(server, action, body=resend_form)[0] == 303 and resend_marker.exists()
        page = request(server, location)[2]
        assert "Coaching requested" in page and "Send coaching email again" not in page
        with open_store(tmp_path, write=True) as store:
            assert store.handle_coaching_request(run.id, now, 0)
        resend_marker.unlink()
        with open_store(tmp_path, write=True) as store, store.db:
            store.db.execute("UPDATE outbox SET state='sent'")
        assert request(server, action, body=resend_form)[0] == 303 and not resend_marker.exists()
        assert 'name="generation" value="1"' in request(server, location)[2]
