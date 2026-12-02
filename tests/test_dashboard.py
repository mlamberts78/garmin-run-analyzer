from __future__ import annotations

import io
import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from errno import EACCES
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

from conftest import START, synthetic_fit

from garmin_run_analyzer.cli import dashboard_requests, read_status
from garmin_run_analyzer.config import Config
from garmin_run_analyzer.dashboard import Dashboard, Handler
from garmin_run_analyzer.fit import decode
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.health_data import DATASETS
from garmin_run_analyzer.payload import build_activity
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.tunnel_status import LAST_REPORT_FILE, STATUS_FILE
from garmin_run_analyzer.util import (
    ENRICHMENT_REQUEST,
    SYNC_REQUEST,
    health_request_path,
    history_request_path,
    process_lock,
    run_retry_path,
    training_request_path,
    utcnow,
    zone_request_path,
)
from garmin_run_analyzer.worker import Worker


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


def configure(tmp_path, monkeypatch, *, calendar_url=""):
    monkeypatch.setattr(Dashboard, "server_bind", lambda _: None)
    monkeypatch.setattr(Dashboard, "server_activate", lambda _: None)
    secret = tmp_path / "dashboard_password"
    secret.write_text("synthetic-dashboard-password")
    secret.chmod(0o600)
    config = Config(data=tmp_path, secrets=tmp_path, calendar_url=calendar_url)
    return Dashboard(("127.0.0.1", 0), config, lambda: {**read_status(config), "worker": "healthy"})


def test_training_shows_upcoming_calendar_entries_to_authenticated_users(tmp_path, monkeypatch):
    now = datetime(2026, 12, 1, 13, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    calls = []

    def fetch(url):
        calls.append(url)
        return (
            b"BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:20261202\n"
            b"SUMMARY:<em>Threshold</em>\nDESCRIPTION:Private notes\nEND:VEVENT\nEND:VCALENDAR"
        )

    monkeypatch.setattr("garmin_run_analyzer.calendar_feed.fetch_calendar", fetch)
    url = "https://connect.garmin.com/modern/calendar/export/synthetic-calendar-token"
    with configure(tmp_path, monkeypatch, calendar_url=url) as server:
        assert request(server, "/summary", password=False)[0] == 401
        assert "Upcoming Garmin workouts" not in request(server, "/summary?date=2026-11-20")[2]
        assert calls == []
        code, _, page = request(server, "/summary")
        assert code == 200 and "Upcoming Garmin workouts" in page
        assert "2026-12-02</td><td>&lt;em&gt;Threshold&lt;/em&gt;" in page
        assert url not in page and "Private notes" not in page
        assert request(server, "/summary")[0] == 200 and calls == [url]


def test_dashboard_run_details_and_download(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        assert request(server, "/", password=False)[0] == 401
        assert request(server, "/", host="invalid/host")[0] == 400
        assert request(server, "/", host="marc-rocky:2000", password=False)[0] == 401
        assert request(server, "/", host="192.168.1.20:2000")[0] == 200
        assert "Bootstrap required" in request(server, "/status")[2]
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
        status, headers, overview = request(server, "/")
        assert status == 200 and "Cache-Control: no-store" in headers
        assert f"/runs/{run.id}" in overview and "Import history or fetch details" in overview
        assert "Healthy" in request(server, "/status")[2]
        detail = request(server, f"/runs/{run.id}")[2]
        assert "Measurements" in detail and "Time series" in detail and "Distance" in detail
        assert "Run timeline" in detail and 'data-track="1"' in detail
        assert (
            "chart-tooltip" in detail
            and "&quot;timezone&quot;:&quot;Europe/Amsterdam&quot;" in detail
        )
        assert request(server, "/dashboard.js")[0] == 200
        assert request(server, "/dashboard.js", password=False)[0] == 401
        status, headers, data = request(server, f"/runs/{run.id}.json")
        assert status == 200 and "attachment" in headers and json.loads(data) == sample
        assert request(server, "/runs/9999999999999999999")[0] == 404
        assert request(server, "/runs/999")[0] == 404
        assert request(server, "/dashboard.css")[0] == 200


def test_dashboard_removes_prompt_editor(tmp_path, monkeypatch):
    with configure(tmp_path, monkeypatch) as server:
        assert "Coaching prompt" not in request(server, "/")[2]
        assert request(server, "/prompt")[0] == 404
        assert request(server, "/prompt", body={"csrf": server.csrf})[0] == 404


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
        assert "Summary only" in page
        assert "Fetch run details (1)" in request(server, "/status")[2]
        form = {"csrf": server.csrf}
        assert request(server, "/enrich", password=False, body=form)[0] == 401
        assert request(server, "/enrich", body=form, origin="null")[0] == 403
        assert request(server, "/enrich", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/enrich", body={"csrf": "incorrect"})[0] == 403
        with process_lock(tmp_path / ".worker.lock"):
            code, headers, _ = request(server, "/enrich", body=form)
        assert code == 303 and "Location: /status?details=queued" in headers
        assert "Details queued" in request(server, "/status?details=queued")[2]
        assert "Historical details requested" in request(server, "/status")[2]
        assert json.loads(request(server, f"/runs/{run.id}.json")[2]) == sample
        assert "Location: /status?details=queued" in request(server, "/enrich", body=form)[1]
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
        assert "Historical runs awaiting details: 1" in request(server, "/status")[2]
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
        assert "MCP tunnel" not in page
        status = request(server, "/status")[2]
        assert "MCP tunnel" in status and "Ready" in status and "Import history" in status
        assert 'name="size"' in page and 'value="60" selected' in page
        assert f"/runs/{run.id}" in page
        assert "No activities on this page" in request(server, "/?quality=summary")[2]
        assert request(server, "/?quality=invalid")[0] == 404
        form = {"csrf": server.csrf, "days": "365"}
        marker = history_request_path(tmp_path, 365)
        assert request(server, "/history", body=form, password=False)[0] == 401
        assert request(server, "/history", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/history", body={**form, "days": "366"})[0] == 400
        assert not marker.exists()
        code, headers, _ = request(server, "/history", body=form)
        assert code == 303 and "Location: /status?history=queued" in headers
        assert marker.is_file() and "Waiting to import 365 days" in request(server, "/status")[2]
        assert request(server, f"/runs/{run.id}/coach", body={"csrf": server.csrf})[0] == 404
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta(
                "history_request_result",
                json.dumps({"at": START.isoformat(), "days": 365, "added": 1, "error": None}),
            )
        marker.unlink()
        assert "1 activity added from 365 days" in request(server, "/status")[2]
        (tmp_path / STATUS_FILE).write_text(
            json.dumps(
                {"state": "ready", "checked_at": (utcnow() - timedelta(minutes=2)).isoformat()}
            )
        )
        assert "Status expired" in request(server, "/status")[2]


def test_dashboard_labels_run_types_and_shows_other_activities(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    start = utcnow() - timedelta(hours=1)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(start.timestamp()))
                for activity_id, kind in enumerate(
                    ("running", "treadmill_running", "virtual_run"), 1
                ):
                    run = Run(activity_id, kind, start, {})
                    store.discover(run, start.timestamp())
                    store.finish(
                        activity_id,
                        start.timestamp(),
                        {**sample, "activity_id": activity_id, "activity_type": kind},
                    )
                rowing = Activity(
                    4, "indoor_rowing", start, {"distance_m": 2000, "stroke_rate_spm": 27}
                )
                store.discover_activity(rowing, start.timestamp())
                store.discover_activity(Activity(5, "walking", start, {}), start.timestamp())
            store.export_pending()
        _, _, page = request(server, "/")
        assert '/runs/1">Run</a>' in page
        assert '/runs/2">Treadmill run</a>' in page
        assert '/runs/3">Virtual run</a>' in page
        assert "<h1>Virtual run</h1>" in request(server, "/runs/3")[2]
        assert "Recent activities" in page
        assert '/activities/4">Indoor rowing</a>' in page
        assert '/activities/5">Walking</a>' in page
        detail = request(server, "/activities/4")[2]
        assert "27 spm" in detail and "Fetch activity details" in detail
        assert request(server, "/activities/4", password=False)[0] == 401
        code, headers, _ = request(server, "/activities/4/retry", body={"csrf": server.csrf})
        assert code == 303 and "Location: /activities/4" in headers
        assert run_retry_path(tmp_path, 4).is_file()
        assert "Retry requested" in request(server, "/activities/4")[2]
        assert "No measurements available" in request(server, "/activities/5")[2]
        assert "/runs/4" not in page
        assert "/activities/4" not in request(server, "/?quality=full")[2]
        with open_store(tmp_path, write=True) as store, store.db:
            fit = decode(synthetic_fit(start, sport="rowing"), running=False)
            report = build_activity(rowing, {"heart_rate_bpm": 150}, fit, 60, [])
            store.finish_activity(4, report, (None, None))
        run_retry_path(tmp_path, 4).unlink()
        detail = request(server, "/activities/4")[2]
        assert "Full report" in detail and "Activity timeline" in detail and "27 spm" in detail
        assert "/activities/4" in request(server, "/?quality=full")[2]


def test_health_dashboard_queues_private_sync_and_reads_shared_health_cache(tmp_path, monkeypatch):
    now = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)

    class SyntheticGarmin:
        def __init__(self):
            self.calls = []

        @contextmanager
        def connect(self, _config, _wait):
            yield self

        def health(self, dataset, _start, end):
            self.calls.append(dataset)
            values = {
                "daily_summary": {"steps": 0, "body_battery_latest": 67},
                "hrv": {"hrv_nightly_average": 46},
                "sleep": {"sleep_duration": 27300},
                "weight": {"weight_kg": 73.4, "body_fat_pct": 18.5, "muscle_mass_kg": 32.6},
            }.get(dataset)
            return (
                {end.isoformat(): {"values": values, "timestamps": {}, "series": {}}}
                if values
                else {}
            )

    source = SyntheticGarmin()
    with configure(tmp_path, monkeypatch) as server:
        assert request(server, "/health", password=False)[0] == 401
        assert "initial Garmin import" in request(server, "/health")[2]
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            store.save_health(
                [
                    (
                        "Europe/Amsterdam",
                        "2026-11-18",
                        "weight",
                        now.timestamp() - 60,
                        json.dumps({"values": {"weight_kg": 74.2}, "timestamps": {}, "series": {}}),
                    ),
                    ("Europe/Amsterdam", "2026-12-01", "weight", now.timestamp() - 60, None),
                ]
            )
        code, _, empty = request(server, "/health")
        assert code == 200 and 'value="2026-12-01"' in empty
        assert "No Garmin measurements" in empty
        assert "Latest saved weigh-in" in empty and "74.2 kg" in empty and "2026-11-18" in empty
        weight_detail = request(server, "/health?date=2026-11-18&days=7&metric=weight_kg")[2]
        assert "Weight history" in weight_detail and "All health measurements" in weight_detail
        assert "Daily readings" not in weight_detail
        assert "No weigh-in is saved for the selected date." in empty
        assert "No weigh-in is saved on or before" in request(server, "/health?date=2026-11-17")[2]
        assert request(server, "/health?date=2026-12-02")[0] == 400
        form = {"csrf": server.csrf, "date": "2026-12-01", "days": "14"}
        assert request(server, "/health/sync", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/health/sync", body={**form, "csrf": "bad"})[0] == 403
        assert request(server, "/health/sync", body={**form, "days": "91"})[0] == 400
        host = "garmin.example.test"
        assert (
            request(server, "/health/sync", body=form, host=host, origin="https://outside.invalid")[
                0
            ]
            == 403
        )
        assert (
            request(server, "/health/sync", body=form, host=host, origin=f"https://{host}:8443")[0]
            == 403
        )
        assert (
            request(
                server,
                "/health/sync",
                body={**form, "csrf": "bad"},
                host=host,
                origin=f"https://{host}",
            )[0]
            == 403
        )
        code, headers, _ = request(
            server, "/health/sync", body=form, host=f"{host}:443", origin=f"https://{host}"
        )
        assert code == 303 and "Location: /health?date=2026-12-01&days=14" in headers
        marker = health_request_path(tmp_path, (now + timedelta(hours=1)).date(), 14)
        assert marker.is_file() and (marker, marker.stat().st_mtime_ns) in dashboard_requests(
            tmp_path
        )
        queued = request(server, "/health")[2]
        assert "Health sync queued" in queued and "Health sync status" in queued
        assert "<td>Body fat</td><td>14</td><td>0</td><td>0</td><td>14</td>" in queued
        assert source.calls == []
        with open_store(tmp_path, write=True) as store, process_lock(tmp_path / ".worker.lock"):
            worker = Worker(
                server.config,
                store,
                source,
                lambda _: None,
                lambda: now,
                health_source=source.connect,
            )
            worker.process_dashboard_requests()
        assert not marker.exists() and len(source.calls) == len(DATASETS)
        coverage = request(server, "/health?date=2026-12-01&days=14")[2]
        assert "Health sync finished with warnings" in coverage
        assert (
            "<td>Muscle mass</td><td>14</td><td>1</td><td>12</td><td>0</td><td>0</td><td>1</td>"
            in coverage
        )
        _, headers, page = request(server, "/health")
        assert "Cache-Control: no-store" in headers and "Last check" in page
        assert "46 ms" in page and "0 steps" in page and "7h 35m" in page
        assert "73.4 kg" in page and "Weight" in page
        assert "18.5 %" in page and "32.6 kg" in page
        assert "Body composition" in page
        for key, label in (("body_fat_pct", "Body fat"), ("muscle_mass_kg", "Muscle mass")):
            assert f"metric={key}" in page
            metric_page = request(server, f"/health?metric={key}")[2]
            assert f"{label} history" in metric_page and "data-health-chart" in metric_page
        assert "data-health-chart" in page and "Daily readings" in page
        assert len(source.calls) == len(
            DATASETS
        )  # Rendering reads SQLite and makes no Garmin calls.


def test_health_metric_week_and_similar_run_links_use_local_activity_types(tmp_path, monkeypatch):
    now = datetime(2026, 11, 30, 18, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    sample = json.loads(Path("docs/examples/run.json").read_text())
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(now.timestamp()))
                for activity_id, kind, when, load in (
                    (100, "road_running", now - timedelta(hours=2), 80),
                    (101, "road_running", now - timedelta(days=2), 55),
                    (102, "treadmill_running", now - timedelta(days=2), 35),
                ):
                    run = Run(activity_id, kind, when, {})
                    payload = {
                        **sample,
                        "activity_id": activity_id,
                        "activity_type": kind,
                        "start_time": when.isoformat(),
                    }
                    payload["metrics"] = {
                        **sample["metrics"],
                        "activity_training_load": {"value": load, "source": "garmin_rest"},
                    }
                    store.discover(run, now.timestamp())
                    store.finish(activity_id, now.timestamp(), payload)
                store.discover_activity(
                    Activity(
                        103, "rowing", now - timedelta(hours=1), {"activity_training_load": 37}
                    ),
                    now.timestamp(),
                )
                health = {
                    "values": {"body_battery_latest": 72},
                    "series": {
                        "body_battery": {
                            "points": [[(now - timedelta(hours=4)).isoformat(), 72]],
                            "unit": "score_0_100",
                        }
                    },
                    "timestamps": {},
                }
                store.save_health(
                    [
                        (
                            "Europe/Amsterdam",
                            "2026-11-30",
                            "body_battery",
                            now.timestamp(),
                            json.dumps(health),
                        )
                    ]
                )
            store.export_pending()
        assert "/weeks/2026-11-30" in request(server, "/summary")[2]
        assert "Weekly training" not in request(server, "/")[2]
        week = request(server, "/weeks/2026-11-30")[2]
        assert "By sport" in week and "/activities/103" in week and "/runs/100" in week
        assert "80.0 pts · 1 of 1 scored" in week and "37.0 pts · 1 of 1 scored" in week
        run = request(server, "/runs/100")[2]
        assert "Similar runs" in run and "/runs/101" in run and "/runs/102" not in run
        assert "80 points" in run
        health = request(server, "/health?metric=body_battery_latest")[2]
        assert "Latest Body Battery history" in health and "&quot;markers&quot;" in health
        assert "/activities/103" in health and "72 / 100" in health
        intraday = json.loads(unescape(re.findall(r'data-health-chart="([^"]+)"', health)[-1]))
        index = intraday["points"].index(72)
        assert intraday["timestamps"][index] == (now - timedelta(hours=4)).isoformat()
        assert intraday["timezone"] == "Europe/Amsterdam"
        form = {"csrf": server.csrf}
        assert (
            request(server, "/runs/100/analysis", body=form, origin="http://outside.invalid")[0]
            == 403
        )
        assert request(server, "/runs/100/analysis", body=form)[0] == 303
        marker = training_request_path(tmp_path, 100)
        assert marker.is_file() and (marker, marker.stat().st_mtime_ns) in dashboard_requests(
            tmp_path
        )
        assert "Analysis queued" in request(server, "/runs/100")[2]


def test_sparse_health_chart_keeps_missing_dates_and_links(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.save_health(
                [
                    (
                        "Europe/Amsterdam",
                        day,
                        "vo2_max",
                        now.timestamp(),
                        json.dumps(
                            {"values": {"vo2_max_generic": value}, "timestamps": {}, "series": {}}
                        ),
                    )
                    for day, value in (("2026-12-01", 49.6), ("2026-12-03", 49.7))
                ]
            )
        page = request(server, "/health?date=2026-12-03&days=7&metric=vo2_max_generic")[2]
        data = json.loads(unescape(re.search(r'data-health-chart="([^"]+)"', page)[1]))
        assert data["points"][-3:] == [49.6, None, 49.7]
        assert data["links"][-1] == "/health?date=2026-12-03&days=7&metric=vo2_max_generic"
        assert data["unit"] == "mL/kg/min"
        assert "Dashes between points span dates without a reading." in page
        assert 'tabindex="0"' in page and 'aria-live="polite"' in page


def test_summary_respects_calendar_periods_and_queues_only_missing_zone_time(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            for activity_id, kind, when, metrics in (
                (
                    101,
                    "walking",
                    datetime(2026, 11, 28, 12, tzinfo=UTC),
                    {"distance_m": 2000, "timer_s": 900},
                ),
                (
                    102,
                    "indoor_rowing",
                    datetime(2026, 11, 30, 12, tzinfo=UTC),
                    {"timer_s": 900, "activity_training_load": 37},
                ),
                (
                    103,
                    "cycling",
                    datetime(2026, 11, 30, 23, 30, tzinfo=UTC),
                    {"distance_m": 10000, "timer_s": 1500},
                ),
            ):
                store.discover_activity(Activity(activity_id, kind, when, metrics), now.timestamp())
            for activity_id, sport, floors, seconds in (
                (101, "DEFAULT", [90, 110, 125, 150, 170], [0, 60, 120, 0, 0, 0]),
                (102, "ROWING", [95, 115, 135, 155, 175], [0, 0, 60, 120, 0, 0]),
            ):
                store.save_training_analysis(
                    activity_id,
                    now.timestamp(),
                    {
                        "zones": {
                            "sport": sport,
                            "floors": floors,
                            "seconds": seconds,
                            "timer_s": 900,
                        }
                    },
                )
            for day, hrv, steps in (
                ("2026-11-28", 40, 1000),
                ("2026-11-30", 50, 0),
                ("2026-12-01", 70, 2000),
            ):
                store.save_health(
                    [
                        (
                            "Europe/Amsterdam",
                            day,
                            "daily_summary",
                            now.timestamp(),
                            json.dumps(
                                {
                                    "values": {"hrv_nightly_average": hrv, "steps": steps},
                                    "timestamps": {},
                                    "series": {},
                                }
                            ),
                        )
                    ]
                )
        month_url = "/summary?period=month&date=2026-11-30"
        week_url = "/weeks/2026-11-30"
        month = request(server, month_url)[2]
        assert "November 2026" in month and "2 of 2 activities" in month
        assert "Zone 2</td><td>3:00" in month and "90 / 110 / 125 / 150 / 170" in month
        assert (
            "/activities/101" in month
            and "/activities/102" in month
            and "/activities/103" not in month
        )
        assert "45 ms" in month and "1,000 steps" in month and "All health measurements" in month
        week = request(server, week_url)[2]
        assert (
            "Week of 2026-11-30" in week
            and "1 of 2 activities" in week
            and "Zone 2</td><td>1:00" in week
        )
        assert "/activities/103" in week and "/activities/101" not in week
        assert "60 ms" in week and "Daily training totals" in week
        day = request(server, "/summary?period=day&date=2026-12-01")[2]
        assert "/activities/103" in day and "/activities/102" not in day and "70 ms" in day
        assert request(server, month_url, password=False)[0] == 401
        assert request(server, "/summary?period=year")[0] == 400
        form = {"csrf": server.csrf, "period": "week", "date": "2026-11-30"}
        assert (
            request(server, "/summary/zones", body=form, origin="http://outside.invalid")[0] == 403
        )
        assert request(server, "/summary/zones", body=form)[0] == 303
        queued = zone_request_path(tmp_path, 103)
        assert queued.is_file() and (queued, queued.stat().st_mtime_ns) in dashboard_requests(
            tmp_path
        )
        assert not zone_request_path(tmp_path, 102).exists()
        month_form = {**form, "period": "month"}
        assert request(server, "/summary/health", body=month_form)[0] == 303
        health = health_request_path(tmp_path, datetime(2026, 11, 30).date(), 30)
        assert health.is_file() and (health, health.stat().st_mtime_ns) in dashboard_requests(
            tmp_path
        )


def test_training_load_shows_personal_run_rating_and_comparable_periods(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 11, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            for activity_id, (day, score) in enumerate(
                [
                    ("2026-09-28T07:00:00+00:00", 30),
                    ("2026-10-01T07:00:00+00:00", 50),
                    ("2026-11-02T07:00:00+00:00", 70),
                    ("2026-11-09T07:00:00+00:00", 60),
                    ("2026-11-10T07:00:00+00:00", 65),
                    ("2026-11-11T19:00:00+00:00", 100),
                    ("2026-11-16T07:00:00+00:00", 55),
                    ("2026-11-17T07:00:00+00:00", 85),
                    ("2026-12-02T07:00:00+00:00", 225.3),
                ],
                start=1,
            ):
                store.discover(
                    Run(
                        activity_id,
                        "running",
                        datetime.fromisoformat(day),
                        {"activity_training_load": score},
                    ),
                    now.timestamp(),
                )
            # A walk without a load score makes this earlier week ineligible for a baseline.
            store.discover_activity(
                Activity(20, "walking", datetime(2026, 11, 23, 8, tzinfo=UTC), {}),
                now.timestamp(),
            )
            store.discover_activity(
                Activity(21, "walking", datetime(2026, 11, 3, 8, tzinfo=UTC), {}),
                now.timestamp(),
            )
        week = request(server, "/summary")[2]
        assert "225.3 pts · 1 of 1 scored" in week
        assert "Training load comparison" in week and "same elapsed calendar days" in week
        assert "132.5 points across 2 prior periods" in week
        assert '<span class="load-level">Very high</span>' in week
        assert "/summary?period=week&amp;date=2026-11-16" in week
        month = request(server, "/summary?period=month&date=2026-12-02")[2]
        assert (
            "60.0 points across 2 prior periods" in month
            and "November 2026" in month
            and "October 2026" in month
        )
        detail = request(server, "/runs/9")[2]
        assert "Very high" in detail and "8 prior scored runs in 90 days" in detail
        day = request(server, "/summary?period=day&date=2026-11-23")[2]
        assert "No load scores are saved for the selected period." in day
        assert "0 of 1 scored" in day and "Limited coverage" in day


def test_dashboard_sync_retry_and_week_boundaries(tmp_path, monkeypatch):
    now = datetime(2026, 10, 26, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    (tmp_path / LAST_REPORT_FILE).write_text(now.isoformat())
    sample = json.loads(Path("docs/examples/run.json").read_text())
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(now.timestamp()))
                for id_, start_hour, km in ((20, 22, 4), (21, 23, 6)):
                    start = datetime(2026, 10, 25, start_hour, 30, tzinfo=UTC)
                    run = Run(id_, "running", start, {})
                    store.discover(run, now.timestamp())
                    sample["metrics"]["distance_m"]["value"] = km * 1000
                    store.finish(run.id, now.timestamp(), sample)
                pending = Run(22, "running", now - timedelta(hours=2), {})
                store.discover(pending, now.timestamp())
                store.db.execute(
                    "UPDATE activities SET import_stage='fit', import_error='fit_timeout', next_attempt=? WHERE id=22",
                    ((utcnow() + timedelta(hours=1)).timestamp(),),
                )
            store.export_pending()
        home = request(server, "/")[2]
        assert "Latest run" in home and "/runs/22" in home and "Import queued" in home
        status = request(server, "/status")[2]
        assert "Last successful MCP report" in status and "26 Oct 2026" in status
        training = request(server, "/summary")[2]
        assert "26 Oct 2026 · This week</a></td><td>1</td><td>6.00 km" in training
        assert "19 Oct 2026</a></td><td>1</td><td>4.00 km" in training
        form = {"csrf": server.csrf}
        assert request(server, "/sync", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/sync", body=form)[0] == 303
        assert (tmp_path / SYNC_REQUEST).exists() and "Garmin sync pending" in request(server, "/")[
            2
        ]
        detail = request(server, "/runs/22")[2]
        assert all(
            x in detail for x in ("FIT error fit_timeout", "Next attempt after", "Retry run import")
        )
        assert request(server, "/runs/22.json")[0] == 404
        assert request(server, "/runs/22/retry", body={"csrf": "invalid"})[0] == 403
        assert request(server, "/runs/22/retry", body=form)[0] == 303
        assert (
            run_retry_path(tmp_path, 22).exists()
            and "Retry requested" in request(server, "/runs/22")[2]
        )
