from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.parse import urlencode

from conftest import START

from garmin_run_analyzer.cli import read_status
from garmin_run_analyzer.config import Config
from garmin_run_analyzer.dashboard import Dashboard, Handler, revision
from garmin_run_analyzer.garmin import Run
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.util import process_lock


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
            assert request(server, "/enrich", body=form)[0] == 409
        code, headers, _ = request(server, "/enrich", body=form)
        assert code == 303 and "Location: /?details=queued" in headers
        assert "Details queued" in request(server, "/?details=queued")[2]
        assert json.loads(request(server, f"/runs/{run.id}.json")[2]) == sample
        assert "Location: /?details=none" in request(server, "/enrich", body=form)[1]
