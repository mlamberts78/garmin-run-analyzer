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
from garmin_run_analyzer.tunnel_status import STATUS_FILE
from garmin_run_analyzer.util import (
    ENRICHMENT_REQUEST,
    history_request_path,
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
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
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
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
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


def test_dashboard_history_and_filters_with_tunnel_status(tmp_path, monkeypatch):
    (tmp_path / STATUS_FILE).write_text(
        json.dumps({"state": "ready", "checked_at": utcnow().isoformat()})
    )
    sample = json.loads(Path("docs/examples/run.json").read_text())
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
        _, _, page = request(server, "/?quality=full&size=60")
        assert "MCP tunnel" in page and "Ready" in page and "Import history" in page
        assert 'name="size"' in page and 'value="60" selected' in page
        assert f"/runs/{run.id}" in page
        assert f"/runs/{run.id}" not in request(server, "/?quality=summary")[2]
        assert request(server, "/?quality=invalid")[0] == 404
        form = {"csrf": server.csrf, "days": "365"}
        marker = history_request_path(tmp_path, 365)
        assert request(server, "/history", body=form, password=False)[0] == 401
        assert request(server, "/history", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/history", body={**form, "days": "366"})[0] == 400
        assert not marker.exists()
        code, headers, _ = request(server, "/history", body=form)
        assert code == 303 and "Location: /?history=queued" in headers
        assert marker.is_file() and "Waiting to import 365 days" in request(server, "/")[2]
        assert request(server, f"/runs/{run.id}/coach", body={"csrf": server.csrf})[0] == 404
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta(
                "history_request_result",
                json.dumps({"at": START.isoformat(), "days": 365, "added": 1, "error": None}),
            )
        marker.unlink()
        assert "1 run added from 365 days" in request(server, "/")[2]
        (tmp_path / STATUS_FILE).write_text(
            json.dumps(
                {"state": "ready", "checked_at": (utcnow() - timedelta(minutes=2)).isoformat()}
            )
        )
        assert "Status expired" in request(server, "/")[2]
